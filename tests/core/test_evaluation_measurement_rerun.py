"""Qualification for a new independent measurement from a frozen SimCraft report."""

from copy import deepcopy
import json
import os
from pathlib import Path
import runpy
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from optpilot._content_identity import request_digest
from optpilot._experiment_store import read_database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_store import read_definition, register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_queries import evaluation_report
from optpilot.evaluation_simulation import (
    evaluation_measurement_playback,
    evaluation_measurement_rerun_materialize as materialize,
    evaluation_measurement_rerun_preview as preview,
)
from optpilot.local_evaluation import inspect_local_deployment, launch_local_evaluation, local_evaluation_status
from optpilot.procedure_runtime import LocalProcedureBackend
from optpilot.simcraft import register_project
from test_candidate_execution import ProviderDouble
from test_function_runtime import BackendDouble, raw_output
from test_simcraft_queue_reference import EXAMPLE, SDK_IMAGE, SDK_PYTHON
from test_simcraft_shared_evaluation import QueueCandidate, _SharedQueueQualification


def source_digest(store, run_id):
    with read_database(store) as db:
        saved = {table: [dict(row) for row in db.execute(
            f"SELECT * FROM evaluation_{table} WHERE evaluation_run_id=? ORDER BY rowid", (run_id,))]
            for table in ("reports", "measurements", "candidate_runs", "connections", "requests", "computations", "scores")}
    return request_digest(saved)


class QueueFunctions(BackendDouble):
    """Run the actual authored Function code with a test execution backend."""

    def __init__(self, store, backend, source):
        function = backend.binding(store)["adapter"]
        super().__init__(SimpleNamespace(store=store, function=function))
        self.config = backend.config
        self.functions = runpy.run_path(str(source))
        self.outputs = {}

    def submit(self, submission_id, request):
        result = super().submit(submission_id, request)
        invocation = request["input"]
        self.outputs[submission_id] = raw_output(json.dumps(
            self.functions[invocation["command"][-1]](invocation["stdin"])))
        return result

    def results(self, identity):
        result = super().results(identity)
        return {**result, "value": self.outputs[identity.removeprefix("native:")]}


@unittest.skipUnless(SDK_PYTHON and os.name == "posix", "Set OPTPILOT_TEST_SIMCRAFT_PYTHON on POSIX.")
class SimCraftMeasurementRerunTest(unittest.TestCase):
    def qualify(self, *, docker=False):
        root = Path(__file__).resolve().parents[2]
        subprocess.run([SDK_PYTHON, str(Path(__file__).resolve()), "docker" if docker else "test-providers"],
                       check=True, timeout=360, env={**os.environ, "PYTHONPATH": str(root / "src")})

    def test_independent_simcraft_rerun_with_test_execution_providers(self):
        self.qualify()

    @unittest.skipUnless(SDK_IMAGE, "Set OPTPILOT_TEST_SIMCRAFT_IMAGE to a pinned local Docker image.")
    def test_independent_simcraft_rerun_with_docker(self):
        self.qualify(docker=True)


class _MeasurementRerunQualification(_SharedQueueQualification):
    def qualify_rerun(self, *, docker):
        fixture_root = os.environ.get("OPTPILOT_TEST_RERUN_FIXTURE")
        if fixture_root:
            root = Path(fixture_root).resolve()
            root.mkdir(parents=True, exist_ok=True)
        else:
            directory = tempfile.TemporaryDirectory(prefix="optpilot-measurement-rerun-")
            self.addCleanup(directory.cleanup)
            root = Path(directory.name).resolve()
        catalog = runpy.run_path(str(EXAMPLE / "run.py"))
        store = root / "ledger"
        catalog["scaffold"](root, interactive=True)
        args = catalog["setup_interactive"](root, SDK_IMAGE or "sha256:" + "1" * 64, "docker" if docker else sys.executable)
        native = register_project(root / "simulation", store, name="simcraft-interactive")
        spec = read_definition(store, args["evaluation_ref"])["document"]
        spec["spec"]["environments"]["queue"] = native["environment"]
        spec["spec"]["assignments"] = [{"participant": "controller", "instances": spec["spec"]["instances"]}]
        args["evaluation_ref"] = register_definition(store, spec, artifact_id="measurement-rerun-test:reference")["ref"]
        query = {"revision": None, "measurement_id": None}

        def drive(name, **args):
            if docker:
                review = inspect_local_deployment(store, **args)
                self.assertTrue(review["ready"], review)
                launch_local_evaluation(store, **args, run_id=name, expected_deployment_id=review["deployment_id"])
                status = local_evaluation_status(state_dir=args["state_dir"], run_id=name)
                self.assertEqual(status["procedure"], {"status": "succeeded", "uncertainty": False})
                return status["evaluation"]
            state = args["state_dir"]
            procedure = LocalProcedureBackend(state / "procedure", resource_store=store)
            options = args["deployment"]["functions"]
            function_backend = DockerExecutionBackend(state / "functions", resource_store=store,
                image_id=options["imageId"], docker_command=sys.executable, enable_score_inputs=True,
                timeout_seconds=options["timeoutSeconds"], max_output_bytes=options["maxOutputBytes"],
                native_engine_reads=options.get("nativeEngineReads", False))
            function = QueueFunctions(store, function_backend, root / "interactive" / "functions.py")
            settings = args["runtime"]["spec"]["backends"]["candidate"]

            class AllQueueDecisions(QueueCandidate):
                def __init__(self, binding):
                    super().__init__(binding)
                    self.fixed_binding = deepcopy(binding)

                def deliver_input(self, submission_id, envelope):
                    result = ProviderDouble.deliver_input(self, submission_id, envelope)
                    payload = envelope["payload"]
                    handle = payload.get("reply_handle")
                    if payload["type"] == "observation" and handle is not None and handle not in self.handles:
                        self.handles.append(handle)
                        self._answer(submission_id, payload["measurement_id"], handle, 1 + (len(self.handles) - 1) % 2)
                    return result

            runner = InteractionEvaluationRunner(store, args["evaluation_ref"], args["runtime"], state_dir=state,
                candidate_backend=AllQueueDecisions(settings), procedure_backend=procedure, function_backend=function,
                initialization_schema=args["deployment"]["initializationSchema"], environment=args["environment"], run_id=name)
            self.addCleanup(runner.close)
            self.addCleanup(self.cancel_procedure, procedure, runner.procedure_submission)
            result = self.step_until(runner, self.when_sealed)
            identity = procedure.inspect(runner.procedure_submission)["backend_execution_id"]
            finished = procedure.inspect(runner.procedure_submission, identity)
            self.assertEqual(finished["status"], "succeeded", procedure.results(identity))
            return result["run"]

        original = drive("original", **args)
        query["revision"] = original["report_revision"]
        before = evaluation_report(store, args["evaluation_ref"], "original", revision=query["revision"])
        original_digest = source_digest(store, "original")
        original_score, = before["report"]["rows"][0]["scores"]
        self.assertEqual(original_score["status"], "complete")
        query["measurement_id"], = original_score["measurement_ids"]
        scope = (store, args["evaluation_ref"], "original")
        if fixture_root:
            print(json.dumps({"store": str(store), "evaluation_version": scope[1], "run_id": scope[2], **query}), flush=True)
        with self.assertRaisesRegex(ValueError, "exactly one assignment"):
            preview(*scope, **{**query, "measurement_id": "unrelated"})

        native_disk_before = (store / "experiments.sqlite3").stat().st_mtime_ns
        first = preview(*scope, **query)
        self.assertEqual(first["status"], "available", first)
        plan = first["plan"]
        self.assertEqual((plan["start_system_time"], plan["end_system_time"]), (0, 4))
        self.assertEqual((plan["candidate_version"], plan["initial"]), (spec["spec"]["participants"]["controller"], catalog["INITIAL"]))
        self.assertEqual((store / "experiments.sqlite3").stat().st_mtime_ns, native_disk_before)
        target = root / "rerun"
        with self.assertRaisesRegex(ValueError, "plan has changed"):
            materialize(*scope, **query, expected_plan_id="0" * 64, state_dir=target)

        with patch("optpilot._simcraft_project._sdk_identity", return_value={"version": "wrong"}):
            self.assertEqual(materialize(*scope, **query, expected_plan_id=plan["id"], state_dir=target),
                             {"status": "unavailable", "reason": "provider_unavailable"})
        self.assertFalse(target.exists())

        if docker:
            launch = materialize(*scope, **query, expected_plan_id=plan["id"], state_dir=target)
        else:
            # Force an executable name without consulting a Docker socket.
            which = shutil.which
            with patch("optpilot._evaluation_measurement_rerun.shutil.which",
                       side_effect=lambda command, *args, **kwargs: sys.executable if command == "docker" else which(command, *args, **kwargs)):
                launch = materialize(*scope, **query, expected_plan_id=plan["id"], state_dir=target)
        self.assertIn("evaluation_ref", launch, launch)
        if not docker:
            # Only the two native image probes are stubbed. The unchanged
            # deployment review must accept the actual generated definition,
            # Procedure Python, pinning, isolated Candidate and Callback host.
            with (patch.object(DockerExecutionBackend, "_connect"), patch.object(CandidateDockerBackend, "_connect")):
                review = inspect_local_deployment(store, **launch, state_dir=target)
            self.assertTrue(review["ready"], review)
        self.assertNotEqual(launch["evaluation_ref"], args["evaluation_ref"])
        self.assertEqual(launch["deployment"]["functions"]["nativeEngineReads"], True)
        self.assertEqual(launch["deployment"]["functions"]["dockerCommand"],
                         shutil.which("docker") if docker else sys.executable)
        source = read_definition(store, launch["evaluation_ref"])["document"]["spec"]["procedure_options"]["source"]
        self.assertEqual(source, {**query, "run_id": "original", "plan_id": plan["id"], "evaluation_version": args["evaluation_ref"]})
        rerun = drive("rerun", **launch, state_dir=target)
        report = evaluation_report(store, launch["evaluation_ref"], "rerun", revision=rerun["report_revision"])["report"]
        self.assertEqual(len(report["rows"]), 1)
        score, = report["rows"][0]["scores"]
        self.assertNotEqual(score["measurement_ids"], original_score["measurement_ids"])
        self.assertEqual((score["status"], score["value"]), ("complete", original_score["value"]))
        self.assertEqual(evaluation_report(store, args["evaluation_ref"], "original", revision=query["revision"]), before)

        with read_database(store) as db:
            rows = db.execute("""SELECT m.*,c.system_id,c.termination_confirmed_at,
                p.closed_at AS candidate_closed_at FROM evaluation_measurements m
                JOIN evaluation_connections c USING(connection_id)
                JOIN evaluation_candidate_runs p ON p.id=m.candidate_run_id ORDER BY m.rowid""").fetchall()
            self.assertEqual([row["evaluation_run_id"] for row in rows], ["original", "rerun"])
            for key in ("measurement_id", "candidate_run_id", "connection_id", "system_id"):
                self.assertNotEqual(rows[0][key], rows[1][key])
            self.assertEqual([row["closing_reason"] for row in rows], ["task_stop", "task_stop"])
            self.assertTrue(all(row["termination_confirmed_at"] and row["candidate_closed_at"] for row in rows))

        self.assertEqual(source_digest(store, "original"), original_digest)
        rerun_scope = (store, launch["evaluation_ref"], "rerun")
        rerun_query = {"revision": rerun["report_revision"], "measurement_id": score["measurement_ids"][0]}
        self.assertEqual(preview(*rerun_scope, **rerun_query)["status"], "available")
        old_events = evaluation_measurement_playback(*scope, **query)["playback"]["events"]
        new_events = evaluation_measurement_playback(*rerun_scope, **rerun_query)["playback"]["events"]
        def event_values(events):
            return [tuple(event[key] for key in ("system_time", "name", "data")) for event in events]

        self.assertEqual(event_values(new_events), event_values(old_events))
        self.assertTrue(new_events and {event["record_id"] for event in new_events}.isdisjoint(
            {event["record_id"] for event in old_events}))

        # These are deliberate mutations of isolated ledger copies. Verify the
        # start proof refuses continuation and shared ownership before any launch.
        blocked = root / "ineligible"
        blocked.mkdir()
        with read_database(store) as db, sqlite3.connect(blocked / "experiments.sqlite3") as copy:
            db.backup(copy)
        copied_scope = (blocked, *scope[1:])
        with sqlite3.connect(blocked / "experiments.sqlite3") as copy:
            copy.execute("""UPDATE evaluation_measurements SET start_json=json_set(start_json,'$.system_time',1)
                WHERE measurement_id=?""", (query["measurement_id"],))
        self.assertEqual(preview(*copied_scope, **query), {"status": "unavailable", "reason": "unrestorable_start"})
        with sqlite3.connect(blocked / "experiments.sqlite3") as copy:
            copy.execute("UPDATE evaluation_measurements SET start_json=? WHERE measurement_id=?",
                         (rows[0]["start_json"], query["measurement_id"]))
            copy.execute("""UPDATE evaluation_runs SET resolution_json=json_set(resolution_json,'$.interaction.shared_host',
                            json('{}')) WHERE id='original'""")
        self.assertEqual(preview(*copied_scope, **query), {"status": "unavailable", "reason": "unsupported_runtime"})


if __name__ == "__main__":
    test = _MeasurementRerunQualification()
    try:
        test.qualify_rerun(docker=sys.argv[1] == "docker")
    finally:
        test.doCleanups()
