"""Local interaction admission preserves reviewed provider and program identities."""

import base64
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from _interaction_real_fixture import METERED_START_PROCEDURE, build_interactive_job_shop
from optpilot import local_evaluation as local
from optpilot import _local_interaction as interaction
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import read_database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._worker_process import ProcessOutput
from optpilot.callback_adapter_runtime import CallbackAdapterHost
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.candidate_runtime import _candidate_backend_binding_matches
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import read_evaluation
from optpilot.evaluation_preflight import preflight_evaluation
from optpilot.procedure_runtime import LocalProcedureBackend, _python_identity
from test_function_runtime import raw_output


@unittest.skipUnless(os.name == "posix", "local interaction requires POSIX")
class LocalInteractionEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="optpilot-local-interaction-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.store, self.state = self.root / "store", self.root / "local"
        self.image = "sha256:" + "1" * 64
        self.candidate = CandidateDockerBackend(self.root / "original-candidate", resource_store=self.store,
            image_id=self.image, docker_command=sys.executable, timeout_seconds=600)
        self.fixture = build_interactive_job_shop(self.store, candidate_backend_binding=self.candidate.binding)
        self.ref, self.runtime = self.fixture["refs"]["evaluation"], self.fixture["runtime"]
        self.deployment = {"initializationSchema": self.fixture["initialization_schema"], "functions": {
            "imageId": self.image, "dockerCommand": sys.executable, "timeoutSeconds": 30, "maxOutputBytes": 65536},
            "candidate": {"imageId": self.image, "dockerCommand": sys.executable, "timeoutSeconds": 600,
                "maxLineBytes": 1048576, "maxStderrBytes": 65536, "maxMessages": 100000, "maxJournalBytes": 67108864}}
        self.args = {"evaluation_ref": self.ref, "runtime": self.runtime, "profile": "interaction",
                     "environment": "factory", "deployment": self.deployment, "state_dir": self.state}
        for provider in (DockerExecutionBackend, CandidateDockerBackend):
            patcher = patch.object(provider, "_connect")
            patcher.start()
            self.addCleanup(patcher.stop)

    def review(self, **overrides):
        return local.inspect_local_deployment(self.store, **{**self.args, **overrides})

    def prepare(self):
        review = self.review()
        self.assertTrue(review["ready"], review)
        return local.prepare_local_evaluation(self.store, **self.args, run_id="interaction-run",
                                             expected_deployment_id=review["deployment_id"])

    def save(self, document):
        return register_definition(self.store, document, artifact_id="test:" + str(len(json.dumps(document))))["ref"]

    def status(self):
        return local.local_evaluation_status(state_dir=self.state, run_id="interaction-run")

    def test_review_uses_real_fixed_programs_without_allocating_or_executing(self):
        original = deepcopy(self.runtime)
        # Identifying the trusted interpreter is a permitted deployment probe;
        # fix that result while prohibiting every authored startup boundary.
        python = _python_identity(sys.executable)
        with (patch("optpilot.procedure_runtime._python_identity", return_value=python),
              patch("subprocess.Popen", side_effect=AssertionError("process started")),
              patch.object(CandidateDockerBackend, "submit", side_effect=AssertionError("candidate started")),
              patch.object(DockerExecutionBackend, "submit", side_effect=AssertionError("function started")),
              patch.object(LocalProcedureBackend, "submit", side_effect=AssertionError("procedure started")),
              patch.object(CallbackAdapterHost, "__init__", side_effect=AssertionError("Adapter started"))):
            review = self.review()
        self.assertTrue(review["ready"], review)
        self.assertEqual(self.runtime, original)
        self.assertFalse((self.state / "launch.json").exists())
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_candidate_readiness_failure_cannot_allocate(self):
        with patch.object(CandidateDockerBackend, "prepare", return_value={"ready": False}):
            review = self.review()
            self.assertFalse(review["ready"])
            self.assertTrue(any("Candidate program" in item["message"] for item in review["readiness"]["errors"]))
            with self.assertRaisesRegex(ValueError, "not ready"):
                local.prepare_local_evaluation(self.store, **self.args, run_id="interaction-run",
                                               expected_deployment_id=review["deployment_id"])
        self.assertFalse((self.state / "launch.json").exists())

    def test_prepare_and_retry_keep_exact_runtime_and_original_candidate_directory(self):
        before = deepcopy(self.runtime)
        first = self.prepare()
        original = (self.state / "launch.json").read_bytes()
        self.assertEqual(first, self.prepare())
        self.assertEqual((self.state / "launch.json").read_bytes(), original)
        manifest = json.loads(original)
        self.assertEqual(manifest["runtime"], before)
        self.assertEqual(manifest["bindings"]["candidate"], before["spec"]["backends"]["candidate"])
        self.assertEqual(manifest["bindings"]["candidate"]["config"]["state_dir"], str(self.candidate.directory))
        self.assertIs(manifest["bindings"]["functions"]["config"]["enable_score_inputs"], True)
        self.assertNotIn("native_engine_reads", manifest["bindings"]["functions"]["config"])
        self.assertFalse((self.state / "providers" / "candidate").exists())
        self.assertEqual(read_evaluation(self.store, "interaction-run")["runtime"], before["spec"])

    def test_native_engine_reads_is_explicit_and_fixed_in_interaction_manifest(self):
        deployment = deepcopy(self.deployment)
        deployment["functions"]["nativeEngineReads"] = True
        review = self.review(deployment=deployment)
        self.assertTrue(review["ready"], review)

        local.prepare_local_evaluation(self.store, **{**self.args, "deployment": deployment}, run_id="interaction-run",
                                       expected_deployment_id=review["deployment_id"])
        manifest = local._read_json(self.state / "launch.json")
        self.assertEqual(manifest["deployment_id"], review["deployment_id"])
        self.assertIs(manifest["deployment"]["functions"]["nativeEngineReads"], True)
        self.assertIs(manifest["bindings"]["functions"]["config"]["native_engine_reads"], True)
        self.assertIs(manifest["bindings"]["functions"]["config"]["enable_score_inputs"], True)

    def test_native_engine_reads_rejects_non_boolean_reviewed_values(self):
        for value in (1, "true", None):
            with self.subTest(value=value):
                deployment = deepcopy(self.deployment)
                deployment["functions"]["nativeEngineReads"] = value
                review = self.review(deployment=deployment)
                self.assertFalse(review["ready"], review)
                self.assertTrue(any("nativeEngineReads must be a boolean" in item["message"]
                                    for item in review["readiness"]["errors"]))
                self.assertFalse((self.state / "launch.json").exists())

    def test_candidate_native_reads_requires_deployment_and_runtime_to_agree(self):
        deployment = deepcopy(self.deployment)
        deployment["candidate"]["nativeEngineReads"] = True
        runtime = deepcopy(self.runtime)
        native_dir = str(self.root / "native-candidate")
        runtime["spec"]["backends"]["candidate"]["config"].update(
            state_dir=native_dir, native_engine_reads=True)
        for overrides in ({"deployment": deployment}, {"runtime": runtime}):
            with self.subTest(overrides=tuple(overrides)), patch.object(
                    CandidateDockerBackend, "__init__", side_effect=AssertionError("journal created")):
                result = self.review(**overrides)
                self.assertFalse(result["ready"])
                self.assertIn("read mode differs", result["readiness"]["errors"][0]["message"])
        review = self.review(deployment=deployment, runtime=runtime)
        self.assertTrue(review["ready"], review)
        local.prepare_local_evaluation(self.store, **{**self.args, "deployment": deployment, "runtime": runtime},
                                       run_id="interaction-run", expected_deployment_id=review["deployment_id"])
        manifest = local._read_json(self.state / "launch.json")
        self.assertIs(manifest["deployment"]["candidate"]["nativeEngineReads"], True)
        self.assertEqual(manifest["bindings"]["candidate"], runtime["spec"]["backends"]["candidate"])

    def test_changed_candidate_caps_or_image_require_new_matching_runtime(self):
        for key, value in (("imageId", "sha256:" + "2" * 64), ("timeoutSeconds", 601),
                           ("maxLineBytes", 512), ("maxStderrBytes", 2048),
                           ("maxMessages", 99), ("maxJournalBytes", 4096)):
            with self.subTest(key=key):
                deployment = deepcopy(self.deployment)
                deployment["candidate"][key] = value
                with patch.object(CandidateDockerBackend, "__init__", side_effect=AssertionError("journal created")):
                    result = self.review(deployment=deployment)
                self.assertFalse(result["ready"])
                self.assertIn("caps differ", result["readiness"]["errors"][0]["message"])

    def test_candidate_credentials_foreign_store_symlink_and_authored_backend_rejected_before_journal(self):
        alias = self.root / "alias"
        alias.symlink_to(self.candidate.directory, target_is_directory=True)
        variants = []
        for label, change in (
            ("credentials", lambda b: b.update(credentials={"credential": "opaque"})),
            ("ledger", lambda b: b["config"].update(resource_store=str(self.root / "foreign"))),
            ("symlink", lambda b: b["config"].update(state_dir=str(alias))),
            ("authored", lambda b: b["adapter"].update(command=["python", "-c", "raise RuntimeError('never')"])),
        ):
            runtime = deepcopy(self.runtime)
            change(runtime["spec"]["backends"]["candidate"])
            variants.append((label, runtime))
        for label, runtime in variants:
            with self.subTest(label=label), patch.object(CandidateDockerBackend, "__init__", side_effect=AssertionError("journal created")):
                self.assertFalse(self.review(runtime=runtime)["ready"])

    def test_runtime_extra_backend_missing_selection_and_distinct_participant_backend_rejected(self):
        for change in (
            lambda r: r["spec"]["backends"].update(unused=deepcopy(r["spec"]["backends"]["candidate"])),
            lambda r: r["spec"].update(participants={}),
            lambda r: r["spec"]["participants"]["controller"].update(generator="candidate"),
        ):
            runtime = deepcopy(self.runtime)
            change(runtime)
            with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
                self.assertFalse(self.review(runtime=runtime)["ready"])

    def with_background(self, **changes):
        instance = deepcopy(self.fixture["documents"]["instance"])
        instance["spec"]["background"].update(changes)
        instance_ref = self.save(instance)
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["instances"] = [instance_ref]
        evaluation["spec"]["assignments"][0]["instances"] = [instance_ref]
        evaluation["spec"]["procedure_options"]["instance"] = instance_ref
        return self.save(evaluation)

    def with_exact_system_stop(self):
        task = deepcopy(self.fixture["documents"]["task"])
        task["spec"]["stop"] = {"sources": {}, "compute": self.fixture["functions"]["score"],
            "schedule": {"every": {"clock": "system", "seconds": 1}}}
        task_ref = self.save(task)
        instance = deepcopy(self.fixture["documents"]["instance"])
        instance["spec"]["task"] = task_ref
        instance_ref = self.save(instance)
        candidate = deepcopy(self.fixture["documents"]["candidate"])
        candidate["spec"]["implementations"][0]["task"] = task_ref
        candidate_ref = self.save(candidate)
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["instances"] = [instance_ref]
        evaluation["spec"]["assignments"][0]["instances"] = [instance_ref]
        evaluation["spec"]["participants"]["controller"] = candidate_ref
        evaluation["spec"]["procedure_options"].update(task=task_ref, instance=instance_ref)
        return self.save(evaluation)

    def test_initial_background_check_passes_deployment_review(self):
        check = {"sources": {"temperature": {"kind": "events", "name": "temperature", "take": "latest",
                                             "window": "system"}}, "compute": self.fixture["functions"]["score"]}
        for schedule in (None, {"at_start": True}):
            with self.subTest(schedule=schedule):
                authored = check if schedule is None else {**check, "schedule": schedule}
                review = self.review(evaluation_ref=self.with_background(checks=[authored]))
                self.assertTrue(review["ready"], review)

    def test_exact_system_stop_passes_local_deployment_inspect_without_starting_runtime(self):
        python = _python_identity(sys.executable)
        with (patch.object(CandidateDockerBackend, "prepare", return_value={"ready": True, "issues": []}),
              patch.object(DockerExecutionBackend, "prepare", return_value={"ready": True, "issues": []}),
              patch.object(LocalProcedureBackend, "prepare", return_value={"ready": True, "issues": []}),
              patch("optpilot.procedure_runtime._python_identity", return_value=python),
              patch("subprocess.Popen", side_effect=AssertionError("inspect started a process"))):
            review = self.review(evaluation_ref=self.with_exact_system_stop())
        self.assertTrue(review["support"]["valid"], review)
        self.assertTrue(review["ready"], review)
        self.assertFalse((self.state / "launch.json").exists())

    def test_unsupported_budget_limits_explain_the_local_launch_rejection(self):
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        limits = [
            ("wall_time_seconds", "hard", "hard wall-time deadline"),
            ("wall_time_seconds", "admission", "wall-time admission deadline"),
            ("docker_execution_count", "hard", "cumulative budget meter"),
            ("trial_count", "admission", "configured Generator provider"),
        ]
        evaluation["spec"]["budget"]["limits"] = [
            {"meter": meter, "limit": 10, "enforcement": enforcement} for meter, enforcement, _ in limits
        ]
        budget = self.save(evaluation)
        with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
            result = self.review(evaluation_ref=budget)
            self.assertTrue(result["validation"]["valid"], result)
            self.assertFalse(result["ready"], result)
            self.assertIsNone(result["readiness"])
            errors = result["support"]["errors"]
            self.assertEqual(len(errors), len(limits), errors)
            for index, (_, _, description) in enumerate(limits):
                self.assertEqual(errors[index]["path"], f"$.evaluation.spec.budget.limits[{index}]")
                self.assertIn(description, errors[index]["message"])
            with self.assertRaisesRegex(ValueError, "hard wall-time deadline"):
                local.prepare_local_evaluation(self.store, **{**self.args, "evaluation_ref": budget},
                    run_id="interaction-budget", expected_deployment_id="review")
        self.assertFalse((self.state / "launch.json").exists())
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 0)

    def value_only_budget_args(self):
        task = deepcopy(self.fixture["documents"]["task"])
        del task["spec"]["decisions"]["dispatching"]
        task_ref = self.save(task)
        instance = deepcopy(self.fixture["documents"]["instance"])
        instance["spec"]["task"] = task_ref
        instance_ref = self.save(instance)
        candidate = deepcopy(self.fixture["documents"]["candidate"])
        candidate["spec"]["implementations"] = [{"task": task_ref, "bindings": {"speed": {
            "kind": "value", "decision": "speed", "value": {"machine": "M1", "speed": 1.25},
            "invoke": {"when": "on_start", "operation": "set_speed"}}}}]
        candidate_ref = self.save(candidate)
        procedure = self.root / "managed-budget-procedure"
        procedure.mkdir()
        (procedure / "procedure.py").write_text('''\
import json
import sys

def read():
    return json.loads(sys.stdin.readline())

def service(identity, method, params):
    print(json.dumps({"id": identity, "method": method, "params": params}), flush=True)
    while True:
        response = read()
        if response["id"] == identity and response["outcome"] != "unconfirmed":
            return response

start = read()
result = service("initial", "start_candidate", {"participant": "controller",
    "candidate": start["evaluation"]["participants"]["controller"], "task": start["options"]["task"]})
assert result["outcome"] == "ok", result
denied = service("over-limit", "close_candidate", {"candidate_run_id": result["value"]})
assert denied["outcome"] == "rejected" and denied["error"]["code"] == "permission_denied", denied
''')
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["instances"] = [instance_ref]
        evaluation["spec"]["assignments"][0]["instances"] = [instance_ref]
        evaluation["spec"]["participants"]["controller"] = candidate_ref
        evaluation["spec"]["procedure"]["source"] = freeze_directory(self.store, procedure)
        evaluation["spec"]["procedure_options"].update(task=task_ref, instance=instance_ref)
        evaluation["spec"]["budget"]["limits"] = [{"meter": "docker_execution_count", "limit": 1, "enforcement": mode}
            for mode in ("admission", "hard")]
        runtime = deepcopy(self.runtime)
        runtime["spec"] = {"backends": {}, "participants": {}}
        deployment = deepcopy(self.deployment)
        del deployment["candidate"]
        deployment["functions"]["meterExecutionCount"] = True
        return {**self.args, "evaluation_ref": self.save(evaluation), "runtime": runtime, "deployment": deployment}

    def test_managed_candidate_local_function_budget_frozen_and_enforced(self):
        args = self.value_only_budget_args()
        disabled = deepcopy(args["deployment"])
        del disabled["functions"]["meterExecutionCount"]
        denied = local.inspect_local_deployment(self.store, **{**args, "deployment": disabled})
        self.assertFalse(denied["ready"], denied)
        self.assertEqual(denied["support"]["errors"][0]["path"], "$.deployment.functions.meterExecutionCount")
        # Use the real provider preparation, journal, staged FunctionRef and
        # controller. Substitute only the Docker daemon transport and its logs.
        with patch.object(CandidateDockerBackend, "__init__", side_effect=AssertionError("Candidate Docker is unnecessary")):
            review = local.inspect_local_deployment(self.store, **args)
            self.assertTrue(review["ready"], review)
            run = local.prepare_local_evaluation(self.store, **args, run_id="interaction-run",
                                                 expected_deployment_id=review["deployment_id"])
        self.assertIsNone(run["evaluation"]["admitted_at"])
        manifest = local._read_json(self.state / "launch.json")
        self.assertIsNone(manifest["bindings"]["candidate"])
        self.assertIs(manifest["bindings"]["functions"]["config"]["meter_execution_count"], True)
        self.assertNotIn("candidate", manifest["bindings"]["docker_executables"])
        container, created, started = "c" * 64, [], []

        def command(backend, arguments, **kwargs):
            if arguments[:2] == ["container", "create"]:
                self.assertFalse(created)
                created.append(container)
                return ProcessOutput(0, container.encode(), b"", 0)
            if arguments[:2] == ["container", "start"]:
                self.assertEqual(arguments[2], container)
                self.assertFalse(started)
                started.append(container)
                return ProcessOutput(0, container.encode(), b"", 0)
            if arguments[:2] == ["container", "logs"]:
                self.assertEqual(arguments[2], container)
                envelope = {"value": raw_output("true"), "raw_stdout_base64": base64.b64encode(b"true").decode(),
                            "raw_stderr_base64": ""}
                return ProcessOutput(0, json.dumps(envelope).encode(), b"", 0)
            self.fail(f"Unexpected Docker command: {arguments}")

        def inspect(backend, name, request):
            self.assertEqual(created, [container])
            state = {"Status": "created"} if not started else {"Status": "exited", "ExitCode": 0,
                "StartedAt": "2026-01-01T00:00:00Z", "FinishedAt": "2026-01-01T00:00:01Z"}
            return {"Id": container, "Image": self.image, "Created": "2026-01-01T00:00:00Z", "State": state}

        # Provider staging makes its captured inputs read-only.
        def unlock_inputs():
            for path in (self.state / "providers" / "functions" / "jobs").rglob("*"):
                if path.is_dir():
                    path.chmod(0o755)
        self.addCleanup(unlock_inputs)
        deadline = time.monotonic() + 30
        with (patch.object(DockerExecutionBackend, "_command", command),
              patch.object(DockerExecutionBackend, "_inspect", inspect),
              patch.object(CandidateDockerBackend, "__init__", side_effect=AssertionError("Candidate Docker is unnecessary"))):
            status = local.resume_local_evaluation(state_dir=self.state, run_id="interaction-run",
                cancel_event=lambda: time.monotonic() >= deadline)
        self.assertIsNotNone(status["evaluation"]["sealed_at"], status)
        self.assertEqual(status["procedure"]["status"], "succeeded")
        self.assertEqual(started, [container])
        self.assertEqual(usage_total(self.store, "interaction-run", "docker_execution_count")["amount"], 1)
        with read_database(self.store) as db:
            computations = list(db.execute("SELECT error_json, attempts_json FROM evaluation_computations ORDER BY rowid"))
        self.assertEqual(len(computations), 2)
        self.assertIsNone(computations[0]["error_json"])
        self.assertEqual(json.loads(computations[1]["error_json"])["code"], "budget_admission_rejected")
        self.assertEqual(json.loads(computations[1]["attempts_json"]), [])

    def test_local_function_execution_count_excludes_program_candidates(self):
        deployment = deepcopy(self.deployment)
        deployment["functions"]["meterExecutionCount"] = True
        with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
            result = self.review(deployment=deployment)
        self.assertFalse(result["ready"], result)
        self.assertEqual(result["support"]["errors"][0]["path"], "$.deployment.functions.meterExecutionCount")
        self.assertFalse((self.state / "launch.json").exists())

    def metered_program_args(self):
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["budget"]["limits"] = [{"meter": "docker_execution_count", "limit": 2,
                                                  "enforcement": mode} for mode in ("admission", "hard")]
        deployment = deepcopy(self.deployment)
        for name in ("functions", "candidate"):
            deployment[name]["meterExecutionCount"] = True
        runtime = deepcopy(self.runtime)
        runtime["spec"]["backends"]["candidate"]["config"].update(
            meter_execution_count=True, state_dir=str(self.root / "metered-candidate"))
        return {**self.args, "evaluation_ref": self.save(evaluation), "runtime": runtime, "deployment": deployment}

    def test_metered_program_review_requires_fixed_config_and_both_explicit_flags(self):
        args = self.metered_program_args()
        for runtime, expected in ((self.runtime, False), (args["runtime"], True)):
            result = preflight_evaluation(self.store, args["evaluation_ref"], runtime,
                                          profile="interaction", environment="factory")
            self.assertTrue(result["validation"]["valid"], result)
            self.assertEqual(result["support"]["valid"], expected, result)
        for name in ("functions", "candidate"):
            with self.subTest(provider=name):
                deployment = deepcopy(args["deployment"])
                del deployment[name]["meterExecutionCount"]
                with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
                    review = local.inspect_local_deployment(self.store, **{**args, "deployment": deployment})
                self.assertFalse(review["ready"], review)
                self.assertIn(f"$.deployment.{name}.meterExecutionCount", [item["path"] for item in review["support"]["errors"]])
        self.assertFalse((self.state / "launch.json").exists())

    def test_metered_program_review_prepares_both_exact_providers_and_freezes_descriptions(self):
        args = self.metered_program_args()
        observed = []
        original = CandidateDockerBackend.prepare

        def prepare_candidate(backend, value, limits):
            observed.append(limits)
            return original(backend, value, limits)

        with (patch.object(CandidateDockerBackend, "prepare", prepare_candidate),
              patch.object(CandidateDockerBackend, "submit", side_effect=AssertionError("candidate started")),
              patch.object(DockerExecutionBackend, "submit", side_effect=AssertionError("function started"))):
            review = local.inspect_local_deployment(self.store, **args)
            self.assertTrue(review["ready"], review)
            local.prepare_local_evaluation(self.store, **args, run_id="metered-program",
                                            expected_deployment_id=review["deployment_id"])
        self.assertTrue(any({limit["enforcement"] for limit in limits} == {"admission", "hard"} for limits in observed))
        manifest = local._read_json(self.state / "launch.json")
        for provider in ("functions", "candidate"):
            self.assertIs(manifest["bindings"][provider]["config"]["meter_execution_count"], True)
            self.assertEqual(set(manifest["bindings"]["descriptions"][provider]["meters"]["docker_execution_count"]["enforcement"]),
                             {"admission", "hard"})
        self.assertEqual(manifest["bindings"]["candidate"], args["runtime"]["spec"]["backends"]["candidate"])

    def test_local_program_and_function_charge_one_budget_and_seal(self):
        args = self.metered_program_args()
        evaluation = read_definition(self.store, args["evaluation_ref"])["document"]
        source = self.root / "local-program-budget-procedure"
        source.mkdir()
        (source / "procedure.py").write_text(METERED_START_PROCEDURE)
        evaluation["spec"]["procedure"]["source"] = freeze_directory(self.store, source)
        args["evaluation_ref"] = self.save(evaluation)
        review = local.inspect_local_deployment(self.store, **args)
        self.assertTrue(review["ready"], review)
        local.prepare_local_evaluation(self.store, **args, run_id="metered-program",
                                       expected_deployment_id=review["deployment_id"])
        created, started, cancelled = set(), set(), set()
        function_id, candidate_id = "c" * 64, "d" * 64
        started_at, finished_at = "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"

        def command(backend, arguments, **kwargs):
            identity = candidate_id if isinstance(backend, CandidateDockerBackend) else function_id
            if arguments[:2] == ["container", "create"]:
                self.assertNotIn(identity, created)
                created.add(identity)
            elif arguments[:2] == ["container", "start"]:
                self.assertEqual(arguments[2], identity)
                self.assertIn(identity, created)
                self.assertNotIn(identity, started)
                started.add(identity)
            elif arguments == ["container", "logs", function_id]:
                envelope = {"value": raw_output("true"), "raw_stdout_base64": base64.b64encode(b"true").decode(),
                            "raw_stderr_base64": ""}
                return ProcessOutput(0, json.dumps(envelope).encode(), b"", 0)
            else:
                self.fail(f"Unexpected Docker command: {arguments}")
            return ProcessOutput(0, identity.encode(), b"", 0)

        def inspect_function(backend, name, request):
            self.assertIn(function_id, created)
            state = {"Status": "created"} if function_id not in started else {"Status": "exited", "ExitCode": 0,
                "StartedAt": started_at, "FinishedAt": finished_at}
            return {"Id": function_id, "Image": self.image, "Created": started_at, "State": state}

        def inspect_candidate(backend, job):
            self.assertIn(candidate_id, created)
            job["container_id"] = candidate_id
            running = candidate_id in started
            if running:
                job["engine_started_at"] = started_at
            return {"Id": candidate_id, "Image": self.image, "Created": started_at,
                    "State": {"Status": "running" if running else "created"}}

        def guardian(backend, job, method, params=None):
            if method == "poll":
                return []
            if method == "deliver":
                return {"message_id": params["message_id"], "sequence": params["sequence"], "phase": "sent"}
            if method == "cancel":
                cancelled.add(candidate_id)
                return {"accepted": True}
            self.assertEqual(method, "inspect")
            if candidate_id not in cancelled:
                return {"status": "running", "uncertainty": False}
            return {"status": "cancelled", "uncertainty": False, "ended_at": 1767225601, "sandbox_empty": True,
                    "result": {"exit_code": 130, "stderr": "", "stderr_bytes": 0, "stderr_truncated": False,
                               "protocol_error": None, "cancelled": True}}

        def unlock_inputs():
            for jobs in (self.state / "providers" / "functions" / "jobs", self.root / "metered-candidate" / "jobs"):
                for path in jobs.rglob("*"):
                    if path.is_dir():
                        path.chmod(0o755)
        self.addCleanup(unlock_inputs)
        deadline = time.monotonic() + 25
        with (patch.object(DockerExecutionBackend, "_command", command), patch.object(DockerExecutionBackend, "_inspect", inspect_function),
              patch.object(CandidateDockerBackend, "_command", command), patch.object(CandidateDockerBackend, "_inspect_container", inspect_candidate),
              patch.object(CandidateDockerBackend, "_rpc", guardian)):
            status = local.resume_local_evaluation(state_dir=self.state, run_id="metered-program",
                cancel_event=lambda: time.monotonic() >= deadline)
        self.assertIsNotNone(status["evaluation"]["sealed_at"], status)
        self.assertEqual(status["procedure"]["status"], "succeeded")
        self.assertEqual(started, {function_id, candidate_id})
        self.assertEqual(usage_total(self.store, "metered-program", "docker_execution_count")["amount"], 2)
        self.assertEqual(usage_total(self.store, "metered-program", "docker_execution_count", participant="controller")["amount"], 1)

    def test_preparation_and_scheduled_checks_are_rejected_before_provider_resolution(self):
        preparation = self.with_background(prepare=[{"operation": "set_speed", "arguments": {"machine": "M1", "speed": 1}}])
        with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
            result = self.review(evaluation_ref=preparation)
            self.assertFalse(result["ready"])
            self.assertTrue(any(item["path"].endswith(".background") for item in result["support"]["errors"]))
            for schedule in ({"every": {"clock": "wall", "seconds": 1}}, {"at_end": True},
                             {"on": [{"kind": "event", "name": "temperature"}]}):
                with self.subTest(schedule=schedule):
                    scheduled = self.with_background(checks=[{"sources": {}, "compute": self.fixture["functions"]["score"],
                                                              "schedule": schedule}])
                    result = self.review(evaluation_ref=scheduled)
                    self.assertFalse(result["ready"])
                    self.assertTrue(any(item["path"].endswith(".background.checks[0].schedule")
                                        for item in result["support"]["errors"]))

    def test_connect_and_environment_backends_are_rejected(self):
        for change in (lambda e: e.update(mode="connect"), lambda e: e["backends"].update(
                extra=deepcopy(self.runtime["spec"]["backends"]["candidate"]))):
            environment = read_definition(self.store, self.fixture["environment"]["environment"])["document"]
            change(environment["spec"])
            evaluation = deepcopy(self.fixture["documents"]["evaluation"])
            evaluation["spec"]["environments"]["factory"] = self.save(environment)
            with patch.object(interaction, "providers", side_effect=AssertionError("provider resolved")):
                self.assertFalse(self.review(evaluation_ref=self.save(evaluation))["ready"])

    def test_resume_passes_reviewed_host_bytes_and_original_provider_to_interaction_runner(self):
        self.prepare()
        manifest = local._read_json(self.state / "launch.json")
        runner = Mock()
        runner.step.return_value = {"run": {"sealed_at": 1}}
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner", return_value=runner) as start:
            status = local.resume_local_evaluation(state_dir=self.state, run_id="interaction-run")
        args = start.call_args
        self.assertEqual(args.args, (str(self.store), self.ref, self.runtime))
        self.assertEqual(args.kwargs["candidate_backend"].config, self.candidate.config)
        host = args.kwargs["approved_host_resolution"]
        self.assertEqual(host["configuration"], {"environment_version": self.fixture["environment"]["environment"],
                                                "run_id": "interaction-run"})
        for key in host.keys() - {"configuration"}:
            self.assertEqual(host[key], manifest["bindings"]["adapter_host"][key])
        runner.close.assert_called_once()
        self.assertEqual(status["profile"], "interaction")

    def test_changed_interpreter_source_or_caps_never_reaches_runner(self):
        self.prepare()
        original = interaction.providers
        def changed(*args, **kwargs):
            bindings, providers, evaluation = original(*args, **kwargs)
            bindings["adapter_host"]["interpreter"]["sha256"] = "changed"
            return bindings, providers, evaluation
        with patch.object(interaction, "providers", side_effect=changed), patch("optpilot._interaction_runner.InteractionEvaluationRunner") as start:
            with self.assertRaisesRegex(ValueError, "Recovery providers differ"):
                local.resume_local_evaluation(state_dir=self.state, run_id="interaction-run")
            start.assert_not_called()
        self.assertIsNone(self.status()["evaluation"]["launch_rejected_at"])

    def test_cancel_before_start_rejects_without_starting_candidate_or_adapter(self):
        self.prepare()
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="interaction-run")
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner") as runner:
            status = local.resume_local_evaluation(state_dir=self.state, run_id="interaction-run")
            runner.assert_not_called()
        self.assertIsNotNone(status["cancel"]["settled_at"])
        self.assertIsNotNone(status["evaluation"]["launch_rejected_at"])

    def test_unknown_startup_cancel_stays_pending_when_callback_recovery_fails(self):
        self.prepare()
        local._write_json(self.state, "startup.json", {"run_id": "interaction-run", "started_at": local._now()})
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="interaction-run")
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner", side_effect=OSError("callback unavailable")):
            with self.assertRaisesRegex(OSError, "callback unavailable"):
                local.resume_local_evaluation(state_dir=self.state, run_id="interaction-run")
        self.assertIsNone(self.status()["cancel"]["settled_at"])
        self.assertIsNone(self.status()["evaluation"]["launch_rejected_at"])

    def test_first_start_rejects_changed_reviewed_host_identity_before_host_construction(self):
        self.prepare()
        bindings, (candidate, functions, procedure), _ = interaction.providers(
            self.store, self.state, self.ref, self.runtime, "factory", self.deployment)
        original = interaction.launch_host_resolution(bindings["adapter_host"], "interaction-run")
        for change in (
            lambda host: host["configuration"].update(run_id="different-run"),
            lambda host: host["configuration"].update(environment_version="different-environment"),
            lambda host: host.update(initialization_schema=False),
            lambda host: host["program"].update(command=["python3", "unexpected.py"]),
            lambda host: host["interpreter"].update(sha256="changed"),
        ):
            host = deepcopy(original)
            change(host)
            with (patch.object(CallbackAdapterHost, "__init__", side_effect=AssertionError("host constructed")),
                  patch.object(LocalProcedureBackend, "submit", side_effect=AssertionError("procedure started")),
                  patch.object(CandidateDockerBackend, "submit", side_effect=AssertionError("candidate started"))):
                with self.assertRaises(ValueError):
                    InteractionEvaluationRunner(self.store, self.ref, self.runtime,
                        state_dir=self.state / "controller-state", candidate_backend=candidate,
                        function_backend=functions, procedure_backend=procedure,
                        initialization_schema=self.fixture["initialization_schema"],
                        environment="factory", run_id="interaction-run", approved_host_resolution=host)
        self.assertIsNone(self.status()["evaluation"]["admitted_at"])
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_candidate_deployment_rejects_function_output_field_and_nonfinite_caps(self):
        for change in (lambda c: c.update(maxOutputBytes=65536), lambda c: c.update(timeoutSeconds=float("inf")),
                       lambda c: c.update(maxMessages=True), lambda c: c.update(maxLineBytes=255),
                       lambda c: c.update(dockerCommand="docker\nignored")):
            candidate = deepcopy(self.deployment["candidate"])
            change(candidate)
            with self.assertRaises(ValueError):
                interaction.candidate_options(candidate)

    def test_candidate_backend_binding_resolves_only_symlinked_interpreter_alias(self):
        binding = self.candidate.binding(self.store)
        alias = self.root / "python-alias"
        alias.symlink_to(sys.executable)
        linked = deepcopy(binding)
        linked["adapter"]["command"][0] = str(alias)
        self.assertTrue(_candidate_backend_binding_matches(binding, linked))

        different = deepcopy(binding)
        different["adapter"]["command"][0] = "/bin/sh"
        self.assertFalse(_candidate_backend_binding_matches(binding, different))

        changed_source = deepcopy(linked)
        changed_source["adapter"]["source"] = "different-source"
        self.assertFalse(_candidate_backend_binding_matches(binding, changed_source))

    def test_functions_binding_normalizes_only_generated_interpreter_path(self):
        original_binding = DockerExecutionBackend.binding
        original_runtime = deepcopy(self.runtime)
        executable = Path(sys.executable)
        alias = executable.parent / ".." / executable.parent.name / executable.name
        captured = []

        def binding_with_dotdot(backend, store):
            binding = original_binding(backend, store)
            captured.append(deepcopy(binding))
            binding["adapter"]["command"][0] = str(alias)
            return binding

        baseline = self.review()
        with patch.object(DockerExecutionBackend, "binding", binding_with_dotdot):
            aliased = self.review()

        self.assertTrue(baseline["ready"], baseline)
        self.assertTrue(aliased["ready"], aliased)
        self.assertEqual(aliased["deployment_id"], baseline["deployment_id"])
        self.assertEqual(self.runtime, original_runtime)
        expected = captured[0]
        expected["adapter"]["command"][0] = os.path.abspath(alias)
        bindings, _, _ = interaction.providers(self.store, self.state, self.ref, self.runtime,
                                               "factory", self.deployment)
        self.assertEqual(bindings["functions"], expected)
        self.assertEqual(bindings["functions"]["adapter"]["command"][0], os.path.abspath(sys.executable))
        if executable.is_symlink():
            self.assertNotEqual(bindings["functions"]["adapter"]["command"][0], str(executable.resolve()))

    def test_provider_resolution_keeps_authored_alias_but_freezes_canonical_live_binding(self):
        alias = self.root / "runtime-python-alias"
        alias.symlink_to(sys.executable)
        authored = deepcopy(self.runtime)
        authored["spec"]["backends"]["candidate"]["adapter"]["command"][0] = str(alias)
        bindings, _, _ = interaction.providers(self.store, self.state, self.ref, authored,
                                               "factory", self.deployment)
        self.assertEqual(authored["spec"]["backends"]["candidate"]["adapter"]["command"][0], str(alias))
        self.assertEqual(bindings["candidate"]["adapter"]["command"][0],
                         str(Path(sys.executable).resolve(strict=True)))
        self.assertTrue(_candidate_backend_binding_matches(
            bindings["candidate"], authored["spec"]["backends"]["candidate"]))


if __name__ == "__main__":
    unittest.main()
