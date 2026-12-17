"""Opt-in controlled experiment. No production hard deadline qualification.

Only the launch capability check for the three known hard limits and Docker's
private VM-clock qualification are substituted. Controller, Adapter, Procedure,
workers, functional outputs and cleanup observations are real.
"""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import test_batch_evaluation_docker as batch
import test_docker_execution_deadline_real as native
from optpilot._batch_support import validate_batch_support
from optpilot._evaluation_execution_deadlines import hard_terminal
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_wall_time import read_wall_time
from optpilot._experiment_store import database
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1"
                     and os.environ.get("OPTPILOT_TEST_GUARDED_BATCH") == "1", "opt-in hard deadline mechanism test")
class GuardedBatchTests(unittest.TestCase):
    metered = False
    configure = batch.BatchEvaluationDockerTests.configure
    open = batch.BatchEvaluationDockerTests.open
    finish = batch.BatchEvaluationDockerTests.finish
    assert_actual_results = batch.BatchEvaluationDockerTests.assert_actual_results
    daemon_clock = native.RealHardDeadlineTests.daemon_clock

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="optpilot-guarded-batch-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = self.root / "store"
        self.image = batch.IMAGE
        self.backend = self.functions = DockerExecutionBackend(self.root / "backend", resource_store=self.store,
            image_id=self.image, hard_wall_time=True, native_engine_reads=True, enable_score_inputs=True)
        self.procedure = LocalProcedureBackend(self.root / "procedure", resource_store=self.store)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.configure()
        document = self.fixture["documents"]["evaluation"]
        limits = document["spec"]["budget"]["limits"]
        limits.append({"meter": "wall_time_seconds", "enforcement": "hard", "limit": 100})
        for participant, duration in [("shortest_first", 72), ("longest_first", 110)]:
            limits.append({"meter": "wall_time_seconds", "enforcement": "hard",
                           "limit": duration, "participant": participant})
        self.launch["evaluation"] = register_definition(self.store, document, artifact_id="guarded-batch")["ref"]

    def cleanup(self):
        if self.runner is not None:
            self.runner.close()
            execution = read_execution(self.store, self.runner.procedure_execution_id)
            if execution["state"]["status"] not in ("succeeded", "failed", "cancelled", "rejected"):
                identity = execution["backend_execution_id"]
                if identity:
                    self.procedure.cancel(identity)
        native.RealHardDeadlineTests.cleanup(self)

    def _only_known_gate(self, store, evaluation, runtime, **kwargs):
        self.assertEqual(evaluation, self.launch["evaluation"])
        validation = validate_batch_support(store, evaluation, runtime, **kwargs)
        self.assertEqual([error.message for error in validation.errors],
                         ["M2 does not enforce this budget limit."] * 3)

    def _blocked_score(self):
        # Change only the declared scoring workload and budget, then register
        # the entire dependent chain. No fixture file or result is rewritten.
        docs = self.fixture["documents"]

        def register(name):
            return register_definition(self.store, docs[name], artifact_id="blocking-" + name)["ref"]

        command = ["python", "-c", """import subprocess,sys,time
sys.stdin.buffer.read()
subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],start_new_session=True)
open("/work/score-started","x").close()
time.sleep(60)
"""]
        docs["task"]["spec"]["score"]["compute"]["command"] = command
        task = register("task")
        docs["instance"]["spec"]["task"] = task
        instance = register("instance")
        evaluation = docs["evaluation"]["spec"]
        for name in evaluation["participants"]:
            docs[name]["spec"]["implementations"][0]["task"] = task
            evaluation["participants"][name] = register(name)
        for assignment in evaluation["assignments"]:
            assignment["instances"] = [instance]
        evaluation["instances"] = [instance]
        evaluation["procedure_options"].update(task=task, instance=instance)
        evaluation["budget"]["limits"][1]["limit"] = 38
        self.launch["evaluation"] = register("evaluation")

    def test_blocked_score_and_detached_child_are_stopped_under_original_participant_deadline(self):
        self._blocked_score()
        with self.assertRaisesRegex(ValueError, "M2 does not enforce this budget limit"):
            self.open()
        marker = None
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=self.daemon_clock()):
            with patch("optpilot._batch_runner.require_batch_support", self._only_known_gate):
                self.open()
            until = time.monotonic() + 90
            while time.monotonic() < until:
                result = self.runner.step()
                if result["run"]["sealed_at"] is not None:
                    break
                if marker is None:
                    with database(self.store) as db:
                        row = db.execute("""SELECT execution_id FROM evaluation_executions e JOIN evaluation_computations c
                            ON e.submission_id='function:'||c.computation_id WHERE c.purpose='score'""").fetchone()
                    if row:
                        saved = read_execution(self.store, row[0])
                        identity = saved["backend_execution_id"]
                        if identity and saved["state"]["status"] == "running":
                            current = self.backend._inspect(identity, saved["request"])
                            self.assertEqual(current["Id"], identity)
                            check = self.backend._command(["container", "exec", "--user", "65532:65532", identity,
                                                           "/usr/bin/test", "-f", "/work/score-started"])
                            if check.returncode == 0:
                                marker = time.time()
                time.sleep(.05)
            else:
                self.fail(str(result["blockers"]))
        self.assertIsNotNone(marker)
        run_id = self.runner.run_id
        participant = read_wall_time(self.store, run_id, participant="shortest_first")
        overall = read_wall_time(self.store, run_id)
        deadline = participant["deadlines"]["hard"]
        with database(self.store) as db:
            identities = [row[0] for row in db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=?",
                                                       (self.backend.backend_id,))]
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            candidate = db.execute("SELECT closed_at FROM evaluation_candidate_runs WHERE participant='shortest_first'").fetchone()[0]
            termination = db.execute("SELECT termination_confirmed_at FROM evaluation_connections").fetchone()[0]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_control_assignments WHERE active=1 OR pending_journal_id IS NOT NULL").fetchone()[0], 0)
        self.assertEqual([item["status"] for item in scores], ["failed"])
        self.assertNotIn("value", scores[0])
        executions = [read_execution(self.store, identity) for identity in identities]
        self.assertTrue(all(hard_terminal(item) for item in executions))
        score = read_execution(self.store, saved["execution_id"])
        self.assertEqual(score["state"]["status"], "failed")
        self.assertEqual(score["request"]["hard_deadline"], deadline)
        self.assertTrue(score["state"]["native"]["hard_stop"]["on_time"])
        self.assertLess(termination, overall["deadlines"]["hard"])
        self.assertIsNotNone(candidate)
        self.assertEqual(result["blockers"], [])
        print(json.dumps({"mechanism_only": True, "production_refused": True, "substituted_vm_clock": True,
                          "procedure_has_native_hard_guard": False, "windows": [overall, participant],
                          "native_ids": [item["backend_execution_id"] for item in executions],
                          "score_container": score["backend_execution_id"], "native": score["state"]["native"],
                          "score_started_marker_observed": marker, "scores": scores, "candidate_closed": candidate,
                          "termination_confirmed": termination, "sealed": result["run"]["sealed_at"]}), flush=True)

    def test_actual_measurement_score_and_cleanup_share_original_deadlines(self):
        with self.assertRaisesRegex(ValueError, "M2 does not enforce this budget limit"):
            self.open()
        self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        clock = self.daemon_clock()
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=clock):
            with patch("optpilot._batch_runner.require_batch_support", self._only_known_gate):
                self.open()
            result = self.finish()
        self.assert_actual_results(result)
        run_id = self.runner.run_id
        windows = {name: read_wall_time(self.store, run_id, participant=name)
                   for name in (None, "shortest_first", "longest_first")}
        deadline = windows[None]["deadlines"]["hard"]
        self.assertLess(result["run"]["sealed_at"], deadline)
        events = []
        with database(self.store) as db:
            rows = db.execute("""SELECT e.execution_id, c.purpose FROM evaluation_executions e
                LEFT JOIN evaluation_computations c ON e.submission_id='function:'||c.computation_id
                WHERE e.backend_id=? ORDER BY e.created_at""", (self.backend.backend_id,)).fetchall()
            measurements = {row["measurement_id"]: dict(row) for row in db.execute(
                "SELECT measurement_id,participant,status,updated_at FROM evaluation_measurements")}
            candidates = [dict(row) for row in db.execute("SELECT participant,closed_at FROM evaluation_candidate_runs")]
            scores = [dict(row) for row in db.execute("SELECT result_json,finished_at FROM evaluation_scores")]
            connection = dict(db.execute("SELECT disconnected_at,termination_confirmed_at FROM evaluation_connections").fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_control_assignments WHERE active=1 OR pending_journal_id IS NOT NULL").fetchone()[0], 0)
        for row in rows:
            execution = read_execution(self.store, row["execution_id"])
            owners = [measurements[link["id"]]["participant"] for link in execution["links"] if link["kind"] == "measurement"]
            expected = min([deadline] + [windows[owner]["deadlines"]["hard"] for owner in owners])
            self.assertEqual(execution["request"]["hard_deadline"], expected)
            self.assertTrue(hard_terminal(execution))
            self.assertEqual(execution["state"]["status"], "succeeded")
            self.assertTrue(execution["state"]["native"]["hard_stop"]["on_time"])
            job = self.backend.journal.read(execution["submission_id"])
            self.assertEqual(job["host_release_intent"]["container_id"], execution["backend_execution_id"])
            self.assertEqual(job["host_release_intent"]["deadline"], expected)
            events.append({"kind": row["purpose"] or "simulation", "owners": owners,
                           "id": execution["backend_execution_id"], "created": execution["created_at"],
                           "stop": execution["state"]["native"]["hard_stop"]})
        self.assertEqual(len(set(event["id"] for event in events)), len(events))
        for person in ("shortest_first", "longest_first"):
            self.assertEqual([event["kind"] for event in events if event["owners"] == [person]],
                             ["context", "call_scope", "call_permissions", "simulation", "score"])
        for record in candidates:
            self.assertLess(record["closed_at"], min(deadline, windows[record["participant"]]["deadlines"]["hard"]))
        self.assertLess(max(connection.values()), deadline)
        print(json.dumps({"mechanism_only": True, "production_refused": True, "substituted_vm_clock": True,
                          "procedure_has_native_hard_guard": False, "windows": list(windows.values()),
                          "executions": events, "measurements": list(measurements.values()), "candidates": candidates,
                          "connection": connection, "scores": scores, "sealed": result["run"]["sealed_at"]}), flush=True)
