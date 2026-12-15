"""Local Generator deployment review, identity and recovery without Docker."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from interactive_job_shop_fixture import INITIALIZATION_SCHEMA
from test_interaction_generator_docker import build_generator_evaluation
from optpilot import local_evaluation as local
from optpilot import _local_interaction as interaction
from optpilot._backend_source import backend_source_snapshot, freeze_backend_source
from optpilot._content_identity import canonical_json_bytes
from optpilot._experiment_store import read_database
from optpilot._candidate_execution import CandidateExecutionManager
from optpilot._evaluation_requests import accept_request
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.callback_adapter_runtime import CallbackAdapterHost
from optpilot.candidate_runtime import CandidateDockerBackend, freeze_generator_sdk
from optpilot.definition_resources import directory_ref, freeze_directory, read_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_preflight import preflight_evaluation
from optpilot.procedure_runtime import LocalProcedureBackend, _python_identity


@unittest.skipUnless(os.name == "posix", "local Generator requires POSIX")
class LocalGeneratorEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="optpilot-local-generator-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.store, self.state = self.root / "store", self.root / "controller"
        self.image = "sha256:" + "1" * 64
        self.backend = CandidateDockerBackend(self.root / "original-generator", resource_store=self.store,
            image_id=self.image, docker_command=sys.executable, timeout_seconds=600)
        self.ref, self.runtime, self.training, self.final = build_generator_evaluation(self.store, self.backend.binding)
        self.deployment = {"initializationSchema": INITIALIZATION_SCHEMA, "functions": {
            "imageId": self.image, "dockerCommand": sys.executable, "timeoutSeconds": 30, "maxOutputBytes": 65536},
            "generator": {"imageId": self.image, "dockerCommand": sys.executable, "timeoutSeconds": 600,
                "maxLineBytes": 1048576, "maxStderrBytes": 65536, "maxMessages": 100000, "maxJournalBytes": 67108864}}
        self.args = {"evaluation_ref": self.ref, "runtime": self.runtime, "profile": "interaction", "environment": "factory",
                     "deployment": self.deployment, "state_dir": self.state}
        for provider in (CandidateDockerBackend, DockerExecutionBackend):
            patcher = patch.object(provider, "_connect")
            patcher.start()
            self.addCleanup(patcher.stop)

    def review(self, **changes):
        return local.inspect_local_deployment(self.store, **{**self.args, **changes})

    def prepare(self):
        review = self.review()
        self.assertTrue(review["ready"], review)
        return local.prepare_local_evaluation(self.store, **self.args, run_id="local-generator",
                                             expected_deployment_id=review["deployment_id"])

    def save(self, document):
        return register_definition(self.store, document, artifact_id="local-generator-test:" + str(len(json.dumps(document))))["ref"]

    def evaluation(self):
        return read_definition(self.store, self.ref)["document"]

    def preflight(self, **changes):
        return preflight_evaluation(self.store, changes.get("evaluation_ref", self.ref), changes.get("runtime", self.runtime),
                                    profile="interaction", environment=changes.get("environment", "factory"))

    def test_static_exact_builtin_preflight_is_read_only_and_never_resolves_provider(self):
        database_file = self.store / "experiments.sqlite3"
        before, runtime = database_file.read_bytes(), deepcopy(self.runtime)
        with (patch("optpilot._backend_source.database", side_effect=AssertionError("write database")),
              patch("optpilot.definition_resources.database", side_effect=AssertionError("write resource")),
              patch.object(CandidateDockerBackend, "__init__", side_effect=AssertionError("provider initialized")),
              patch("subprocess.Popen", side_effect=AssertionError("process started")),
              patch("socket.create_connection", side_effect=AssertionError("socket connected"))):
            value = self.preflight()
        self.assertTrue(value["validation"]["valid"], value)
        self.assertTrue(value["support"]["valid"], value)
        self.assertEqual(before, database_file.read_bytes())
        self.assertEqual(runtime, self.runtime)
        self.assertFalse(self.state.exists())

    def test_snapshot_and_freeze_have_identical_manifest_and_bytes(self):
        source = self.root / "source"
        source.mkdir()
        (source / "entry.py").write_text("pass\n")
        (source / "nested").mkdir()
        (source / "nested/schema.json").write_text('{"type":"null"}\n')
        manifest, content = backend_source_snapshot(source, include_file_symlinks=False)
        ref = freeze_backend_source(self.store, source, include_file_symlinks=False)
        self.assertEqual(ref, {"class": "Directory", "ref": directory_ref(canonical_json_bytes(manifest))})
        self.assertEqual(read_directory(self.store, ref), manifest)
        self.assertEqual(len(content), 2)

    def test_review_prepares_original_generator_sdk_options_and_grants_without_execution(self):
        original, captured = deepcopy(self.runtime), []
        prepare = CandidateDockerBackend.prepare
        def checked(provider, value, limits=None):
            captured.append(deepcopy((value, limits)))
            return prepare(provider, value, limits)
        python = _python_identity(sys.executable)
        with (patch.object(CandidateDockerBackend, "prepare", checked),
              patch("optpilot.procedure_runtime._python_identity", return_value=python),
              patch("subprocess.Popen", side_effect=AssertionError("authored process")),
              patch.object(CallbackAdapterHost, "__init__", side_effect=AssertionError("host started")),
              patch.object(CandidateDockerBackend, "submit", side_effect=AssertionError("generator submitted")),
              patch.object(DockerExecutionBackend, "submit", side_effect=AssertionError("function submitted")),
              patch.object(LocalProcedureBackend, "submit", side_effect=AssertionError("procedure submitted"))):
            review = self.review()
        self.assertTrue(review["ready"], review)
        self.assertEqual(self.runtime, original)
        self.assertEqual(len(captured), 2)
        sdk = freeze_generator_sdk(self.store)
        expected = {json.dumps(read_definition(self.store, ref)["document"]["spec"]["options"], sort_keys=True)
                    for name, ref in self.evaluation()["spec"]["participants"].items() if name != "reference"}
        self.assertEqual({json.dumps(value["start"]["payload"]["options"], sort_keys=True) for value, _ in captured}, expected)
        for value, limits in captured:
            self.assertEqual(value["sdk"], sdk)
            self.assertEqual(value["start"]["payload"]["role"], "generator")
            self.assertEqual(value["start"]["payload"]["instances"], [self.training])
            self.assertEqual((value["resources"], limits), ([], []))
        with read_database(self.store) as db:
            for table in ("evaluation_runs", "evaluation_actors", "evaluation_executions"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    def test_prepare_keeps_original_runtime_and_provider_directory_in_manifest(self):
        state = self.prepare()
        self.assertIsNone(state["evaluation"]["admitted_at"])
        manifest = local._read_json(self.state / "launch.json")
        self.assertEqual(manifest["runtime"], self.runtime)
        self.assertEqual(manifest["bindings"]["generator"], self.backend.binding(self.store))
        self.assertIsNone(manifest["bindings"]["candidate"])
        self.assertEqual(manifest["bindings"]["generator"]["config"]["state_dir"], str(self.backend.directory))
        self.assertIn("generator", manifest["bindings"]["docker_executables"])
        self.assertNotIn("candidate", manifest["bindings"]["docker_executables"])
        bindings, providers, _ = interaction.providers(self.store, self.state, self.ref, self.runtime, "factory", self.deployment)
        self.assertEqual(len(providers), 3)
        self.assertIsNone(providers[0])
        self.assertEqual(bindings, manifest["bindings"])

    def test_resume_twice_passes_same_original_generator_and_no_candidate_backend(self):
        self.prepare()
        calls = []
        def runner(*args, **kwargs):
            calls.append((args, kwargs))
            result = Mock()
            result.step.return_value = {"run": {"sealed_at": 1}}
            return result
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner", side_effect=runner):
            for _ in range(2):
                local.resume_local_evaluation(state_dir=self.state, run_id="local-generator")
        for args, kwargs in calls:
            self.assertEqual(args, (str(self.store), self.ref, self.runtime))
            self.assertIsNone(kwargs["candidate_backend"])
            self.assertEqual(kwargs["generator_backend"].config, self.backend.config)
            self.assertEqual(kwargs["run_id"], "local-generator")
            self.assertEqual(kwargs["approved_host_resolution"]["configuration"]["run_id"], "local-generator")

    def test_cancel_before_effects_never_starts_generator_or_host(self):
        self.prepare()
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="local-generator")
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner", side_effect=AssertionError("runner started")):
            result = local.resume_local_evaluation(state_dir=self.state, run_id="local-generator")
        self.assertIsNotNone(result["evaluation"]["launch_rejected_at"])
        self.assertIsNotNone(result["cancel"]["settled_at"])

    def test_unknown_startup_cancel_preserves_original_unsealed_run_on_recovery_failure(self):
        self.prepare()
        local._write_json(self.state, "startup.json", {"run_id": "local-generator", "started_at": local._now()})
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="local-generator")
        with patch("optpilot._interaction_runner.InteractionEvaluationRunner", side_effect=OSError("original unavailable")):
            with self.assertRaisesRegex(OSError, "original unavailable"):
                local.resume_local_evaluation(state_dir=self.state, run_id="local-generator")
        result = local.local_evaluation_status(state_dir=self.state, run_id="local-generator")
        self.assertIsNone(result["evaluation"]["sealed_at"])
        self.assertIsNone(result["evaluation"]["launch_rejected_at"])
        self.assertIsNone(result["cancel"]["settled_at"])

    def test_changed_recovered_generator_identity_is_rejected_before_runner(self):
        self.prepare()
        original = interaction.providers
        def changed(*args, **kwargs):
            bindings, providers, evaluation = original(*args, **kwargs)
            bindings["descriptions"]["generator"]["backend_id"] = "different"
            return bindings, providers, evaluation
        with (patch.object(interaction, "providers", side_effect=changed),
              patch("optpilot._interaction_runner.InteractionEvaluationRunner") as runner):
            with self.assertRaisesRegex(ValueError, "Recovery providers differ"):
                local.resume_local_evaluation(state_dir=self.state, run_id="local-generator")
            runner.assert_not_called()

    def test_changed_fixed_backend_or_extra_selection_fails_static_support(self):
        mutations = [lambda value: value["spec"]["backends"]["generator"].update(credentials={"secret": "name"}),
            lambda value: value["spec"]["backends"]["generator"]["adapter"]["command"].append("--different"),
            lambda value: value["spec"]["backends"]["generator"]["config"].update(meter_execution_count=True),
            lambda value: value["spec"]["backends"].update(unused=deepcopy(value["spec"]["backends"]["generator"])),
            lambda value: value["spec"]["participants"]["search"].update(candidate="generator"),
            lambda value: value["spec"]["participants"].pop("search")]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                runtime = deepcopy(self.runtime)
                mutate(runtime)
                result = self.preflight(runtime=runtime)
                self.assertFalse(result["validation"]["valid"] and result["support"]["valid"])

    def test_arbitrary_authored_backend_source_cannot_claim_builtin_module(self):
        runtime = deepcopy(self.runtime)
        source = self.root / "fake-backend"
        source.mkdir()
        (source / "adapter.py").write_text("raise AssertionError('never run')\n")
        runtime["spec"]["backends"]["generator"]["adapter"]["source"] = freeze_directory(self.store, source)
        self.assertFalse(self.preflight(runtime=runtime)["support"]["valid"])

    def test_generator_deployment_required_and_candidate_or_metering_rejected(self):
        for key, value in (("generator", None), ("candidate", None)):
            deployment = deepcopy(self.deployment)
            deployment[key] = value
            self.assertFalse(self.review(deployment=deployment)["ready"])
        for flag in (False, True):
            deployment = deepcopy(self.deployment)
            deployment["generator"]["meterExecutionCount"] = flag
            self.assertFalse(self.review(deployment=deployment)["ready"])
        deployment = deepcopy(self.deployment)
        deployment["functions"]["meterExecutionCount"] = True
        self.assertFalse(self.review(deployment=deployment)["ready"])

    def test_deployment_caps_image_native_mode_and_executable_must_match(self):
        for name, value in (("maxMessages", 99), ("imageId", "sha256:" + "2" * 64),
                            ("nativeEngineReads", True), ("dockerCommand", "/bin/echo")):
            with self.subTest(name=name):
                deployment = deepcopy(self.deployment)
                deployment["generator"][name] = value
                self.assertFalse(self.review(deployment=deployment)["ready"])

    def test_generator_preparation_failure_blocks_review_and_allocation(self):
        with patch.object(CandidateDockerBackend, "prepare", return_value={"ready": False, "issues": ["missing image"]}):
            result = self.review()
        self.assertFalse(result["ready"])
        self.assertTrue(any("Generator program" in item["message"] for item in result["readiness"]["errors"]))
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 0)

    def test_only_trial_count_budgets_are_supported(self):
        for meter in ("wall_time_seconds", "docker_execution_count", "unknown"):
            evaluation = self.evaluation()
            evaluation["spec"]["budget"]["limits"] = [{"meter": meter, "limit": 1, "enforcement": "hard"}]
            self.assertFalse(self.preflight(evaluation_ref=self.save(evaluation))["support"]["valid"])

    def test_connect_background_and_direct_program_are_rejected(self):
        evaluation = self.evaluation()
        environment = read_definition(self.store, evaluation["spec"]["environments"]["factory"])["document"]
        environment["spec"]["mode"] = "connect"
        evaluation["spec"]["environments"]["factory"] = self.save(environment)
        self.assertFalse(self.preflight(evaluation_ref=self.save(evaluation))["support"]["valid"])
        evaluation = self.evaluation()
        candidate = read_definition(self.store, evaluation["spec"]["participants"]["reference"])["document"]
        candidate["spec"]["implementations"][0]["bindings"]["speed"] = {
            "kind": "program", "decisions": ["speed"], "program": evaluation["spec"]["procedure"],
            "options": evaluation["spec"]["procedure_options"]}
        evaluation["spec"]["participants"]["reference"] = self.save(candidate)
        runtime = deepcopy(self.runtime)
        runtime["spec"]["participants"]["reference"] = {"candidate": "generator"}
        self.assertFalse(self.preflight(evaluation_ref=self.save(evaluation), runtime=runtime)["support"]["valid"])
        evaluation = self.evaluation()
        instance = read_definition(self.store, self.final)["document"]
        instance["spec"]["background"]["checks"] = [{"sources": {}, "compute": evaluation["spec"]["permissions"]}]
        replacement = self.save(instance)
        evaluation["spec"]["instances"] = [self.training, replacement]
        evaluation["spec"]["assignments"][0]["instances"] = [replacement]
        self.assertFalse(self.preflight(evaluation_ref=self.save(evaluation))["support"]["valid"])

    def test_generator_without_trials_or_budgets_can_be_reviewed(self):
        evaluation = self.evaluation()
        evaluation["spec"]["trials"] = {}
        evaluation["spec"]["budget"]["limits"] = []
        self.assertTrue(self.review(evaluation_ref=self.save(evaluation))["ready"])

    def test_no_generator_participant_cannot_add_unused_generator_deployment(self):
        evaluation = self.evaluation()
        candidate = evaluation["spec"]["participants"]["reference"]
        evaluation["spec"].update(participants={"search": candidate}, trials={}, budget={"limits": []})
        runtime = {**self.runtime, "spec": {"backends": {}, "participants": {}}}
        result = self.review(evaluation_ref=self.save(evaluation), runtime=runtime)
        self.assertFalse(result["ready"])
        self.assertTrue(any(item["path"] == "$.deployment.generator" for item in result["support"]["errors"]))


class GeneratedCandidateLocalScopeTests(unittest.TestCase):
    def test_legal_program_publication_is_saved_but_cannot_start_without_candidate_backend(self):
        from test_generator_candidate_selection import GeneratorCandidateSelectionTest

        fixture = GeneratorCandidateSelectionTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        candidate = fixture.candidate_spec()
        candidate["implementations"][0]["bindings"]["with/~slash"] = {
            "kind": "program", "decisions": ["x"], "options": None,
            "program": {**fixture.function, "options_schema": {"type": "null"}}}
        published = fixture.dispatch("publish-program", "publish_candidate", {"candidate": candidate})
        self.assertEqual(published["outcome"], "ok", published)
        self.assertEqual(read_definition(fixture.store, published["value"])["document"]["spec"], candidate)
        manager = CandidateExecutionManager(fixture.store, fixture.run_id, backend=None)
        coordinator = SimpleNamespace(store=fixture.store, run_id=fixture.run_id, candidates=manager)
        services = InteractionProcedureServices(coordinator, generators=object())
        params = {"participant": "search", "candidate": published["value"], "task": fixture.task}
        journal = accept_request(fixture.store, channel="service", scope_id=fixture.run_id + "-procedure",
            actor_run_id=fixture.run_id + "-procedure", evaluation_run_id=fixture.run_id,
            request_id="start-program", method="start_candidate", params=params)
        with read_database(fixture.store) as db:
            before = {table: db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                      for table in ("evaluation_candidate_runs", "evaluation_actors", "evaluation_executions")}
        with patch.object(CandidateDockerBackend, "submit", side_effect=AssertionError("Candidate submitted")):
            reply = services.start_candidate(fixture.store, journal["journal_id"], params)
        self.assertEqual(reply["outcome"], "unsupported", reply)
        self.assertEqual(reply["error"]["code"], "candidate_start_unavailable")
        with read_database(fixture.store) as db:
            after = {table: db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in before}
        self.assertEqual(before, after)
