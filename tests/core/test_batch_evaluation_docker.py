"""Opt-in complete Evaluations using the real simulator, host and Docker.

No simulator score, FunctionRef result, native status or raw message is mocked.
The crash test exits the actual controller immediately after a native business
submission, before its Core BackendStatus update, then reopens the same run.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from _batch_real_fixture import build_batch_job_shop
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database
from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.definition_resources import materialize_resource
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"
CONTROLLER = r'''
import json, os, sys, time
from pathlib import Path
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._experiment_store import database
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend
root=Path(sys.argv[1]); value=json.loads((root/'launch.json').read_text()); store=root/'store'
backend=DockerExecutionBackend(root/('docker-metered' if value['metered'] else 'docker'),resource_store=store,image_id=value['image'],timeout_seconds=15,max_output_bytes=65536,
    meter_execution_count=value['metered'])
function_backend=DockerExecutionBackend(root/'functions',resource_store=store,image_id=value['image'],timeout_seconds=15,max_output_bytes=65536) if value['metered'] else backend
procedure=LocalProcedureBackend(root/'procedure',resource_store=store)
submit=backend.submit
def crash_after_effect(submission,request):
    result=submit(submission,request)
    if submission.startswith('batch:') and result.get('backend_execution_id'):
        with database(store) as db:
            execution=db.execute('SELECT execution_id FROM evaluation_executions WHERE submission_id=?',(submission,)).fetchone()[0]
            if value['metered']:
                reservation=db.execute('SELECT execution_id,closed_at FROM evaluation_budget_reservations WHERE submission_id=?',(submission,)).fetchone()
                assert tuple(reservation) == (execution, None)
        with open(root/'crash.json','w') as stream:
            json.dump({'submission_id':submission,'native_id':result['backend_execution_id'],'execution_id':execution},stream)
            stream.flush();os.fsync(stream.fileno())
        os._exit(91)
    return result
backend.submit=crash_after_effect
runner=BatchEvaluationRunner(store,value['evaluation'],value['runtime'],state_dir=root/'controller',simulation_backend=backend,
    procedure_backend=procedure,function_backend=function_backend,initialization_schema=value['initialization_schema'],run_id=value['run_id'])
deadline=time.monotonic()+180
while time.monotonic()<deadline:
    runner.step();time.sleep(.05)
raise RuntimeError('No actual batch submission reached the requested crash boundary.')
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for real batch Evaluation")
class BatchEvaluationDockerTests(unittest.TestCase):
    metered = False

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-batch-e2e-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.backend, self.procedure, self.functions = self.providers()
        self.configure()

    def configure(self):
        program = freeze_batch_adapter_program(self.store)

        def compose(path):
            with tempfile.TemporaryDirectory() as temporary:
                source = materialize_resource(self.store, program["source"], Path(temporary) / "core")
                shutil.copytree(source, path, dirs_exist_ok=True)

        limits = [{"meter": "docker_execution_count", "limit": 2, "enforcement": "hard"},
                  {"meter": "docker_execution_count", "limit": 1, "participant": "shortest_first", "enforcement": "admission"}]
        self.fixture = build_batch_job_shop(self.store, backend_binding=self.backend.binding,
            adapter_program=lambda source: {**program, "source": source}, compose_environment=compose,
            budget_limits=limits if self.metered else ())
        self.launch = {"image": self.image, "evaluation": self.fixture["refs"]["evaluation"], "runtime": self.fixture["runtime"],
                       "initialization_schema": self.fixture["schemas"]["problem"], "run_id": "real-batch-evaluation",
                       "metered": self.metered}
        (self.root / "launch.json").write_text(json.dumps(self.launch))

    def providers(self):
        state_dir = self.root / ("docker-metered" if self.metered else "docker")
        backend = DockerExecutionBackend(state_dir, resource_store=self.store, image_id=self.image,
                                         timeout_seconds=15, max_output_bytes=65536, meter_execution_count=self.metered)
        functions = (DockerExecutionBackend(self.root / "functions", resource_store=self.store, image_id=self.image,
                                            timeout_seconds=15, max_output_bytes=65536) if self.metered else backend)
        return backend, LocalProcedureBackend(self.root / "procedure", resource_store=self.store), functions

    def open(self):
        self.runner = BatchEvaluationRunner(self.store, self.launch["evaluation"], self.launch["runtime"],
            state_dir=self.root / "controller", simulation_backend=self.backend, procedure_backend=self.procedure,
            function_backend=self.functions, initialization_schema=self.launch["initialization_schema"], run_id=self.launch["run_id"])
        return self.runner

    def finish(self):
        deadline = time.monotonic() + 240
        result = None
        while time.monotonic() < deadline:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                return result
            time.sleep(.05)
        self.fail("Actual Evaluation did not seal: " + json.dumps(result, ensure_ascii=False) + " workspace=" + str(self.root))

    def assert_actual_results(self, result):
        self.assertIsNotNone(result["run"]["activity_ended_at"])
        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores ORDER BY accepted_order")]
            calls = [dict(row) for row in db.execute("SELECT * FROM evaluation_calls ORDER BY rowid")]
            methods = [dict(row) for row in db.execute("SELECT method,progress_json FROM evaluation_requests WHERE channel='service'")]
            computations = [dict(row) for row in db.execute("SELECT purpose,attempts_json,finished_at FROM evaluation_computations")]
            procedure = db.execute("SELECT state_json FROM evaluation_actors WHERE role='procedure'").fetchone()
            instances = db.execute("SELECT COUNT(DISTINCT system_id) FROM evaluation_connections").fetchone()[0]
            measurements = [dict(row) for row in db.execute("SELECT * FROM evaluation_measurements ORDER BY rowid")]
        self.assertEqual([score["value"]["makespan"] for score in scores], [23.0, 18.0])
        self.assertTrue(all(score["status"] == "complete" for score in scores))
        self.assertEqual(len(calls), 2)
        self.assertEqual(instances, 1)
        self.assertEqual(json.loads(procedure[0])["status"], "succeeded")
        self.assertTrue(all(json.loads(item["progress_json"])["procedure_service"]["permissions_computation_id"] for item in methods))
        self.assertTrue(all(item["finished_at"] is not None and len(json.loads(item["attempts_json"])) == 1 for item in computations))
        self.assertTrue({"context", "call_scope", "call_permissions", "permissions", "score"} <= {item["purpose"] for item in computations})
        native_ids = []
        for call in calls:
            state = json.loads(call["state_json"])
            self.assertEqual((state["status"], state["uncertainty"], state["result_status"]), ("succeeded", False, "available"))
            self.assertTrue(json.loads(call["record_ids_json"]))
            executions = json.loads(call["execution_ids_json"])
            self.assertEqual(len(executions), 1)
            execution = read_execution(self.store, executions[0])
            self.assertEqual(execution["state"]["status"], "succeeded")
            self.assertEqual(execution["result"]["value"]["exit_code"], 0)
            native_ids.append(execution["backend_execution_id"])
        self.assertEqual(len(set(native_ids)), 2)
        for measurement, call in zip(measurements, calls, strict=True):
            evidence = json.loads(measurement["record_ids_json"])
            self.assertTrue(evidence, "Task Sources must retain the actual selected original record IDs")
            self.assertTrue(set(evidence).issubset(json.loads(call["record_ids_json"])))
            uses = read_measurement(self.store, measurement["measurement_id"])["execution_use"]
            # Context, scope, call permission, simulation and Score actually run.
            self.assertGreaterEqual(len(uses), 5)
            self.assertEqual(len({item["execution_id"] for item in uses}), len(uses))
            self.assertTrue(set(json.loads(call["execution_ids_json"])).issubset({item["execution_id"] for item in uses}))
            for use in uses:
                self.assertIn("end", use)
                self.assertLessEqual(use["start"]["wall_time"], use["end"]["wall_time"])
                self.assertLessEqual(use["start"]["position"], use["end"]["position"])
                execution = read_execution(self.store, use["execution_id"])
                self.assertIn({"kind": "measurement", "id": measurement["measurement_id"]}, execution["links"])
        self.assertEqual(len(result["report"]["rows"]), 2)
        return calls

    def test_two_real_candidates_finish_distinct_scores_and_complete_cleanup(self):
        self.open()
        self.assert_actual_results(self.finish())

    def test_actual_controller_crash_after_native_submit_reuses_original_effect(self):
        self.check_actual_controller_crash()

    def test_real_budget_is_staged_before_submit_and_settles_after_controller_crash(self):
        self.metered = True
        self.backend, self.procedure, self.functions = self.providers()
        self.configure()
        self.check_actual_controller_crash()
        run_id = self.launch["run_id"]
        with database(self.store) as db:
            submissions = [row[0] for row in db.execute("""SELECT submission_id FROM evaluation_executions
                          WHERE submission_id LIKE 'batch:%' ORDER BY created_at""")]
        self.assertEqual(len(submissions), 2)
        for submission in submissions:
            reservation = find_budget_reservation(self.store, self.backend.backend_id, submission)
            self.assertEqual(reservation["closing"]["kind"], "settled")
            self.assertEqual(len(reservation["closing"]["final_cost_ids"]), 1)
            self.assertEqual(reservation["closing"]["hard_overruns"], [])
            self.assertEqual(reservation["plan"]["applied_limits"][-1], {
                "meter": "docker_execution_count", "limit": 1, "enforcement": "hard",
            })
        self.assertEqual(usage_total(self.store, run_id, "docker_execution_count")["amount"], 2)
        for participant in ("shortest_first", "longest_first"):
            self.assertEqual(usage_total(self.store, run_id, "docker_execution_count", participant=participant)["amount"], 1)

    def check_actual_controller_crash(self):
        child = subprocess.Popen([sys.executable, "-c", CONTROLLER, str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, errors = child.communicate(timeout=190)
        except BaseException:
            child.kill()
            child.wait(timeout=10)
            raise
        self.assertEqual(child.returncode, 91, (output, errors))
        crash = json.loads((self.root / "crash.json").read_text())
        self.backend, self.procedure, self.functions = self.providers()
        # EOF triggers the old provider's actual shutdown; wait for its local
        # process lock to release instead of inventing another provider identity.
        deadline = time.monotonic() + 10
        while True:
            try:
                self.open()
                break
            except ValueError as error:
                if not isinstance(error.__cause__, BlockingIOError):
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        calls = self.assert_actual_results(self.finish())
        original = read_execution(self.store, crash["execution_id"])
        self.assertEqual(original["submission_id"], crash["submission_id"])
        self.assertEqual(original["backend_execution_id"], crash["native_id"])
        self.assertIn(crash["execution_id"], json.loads(calls[0]["execution_ids_json"]))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions WHERE submission_id LIKE 'batch:%'").fetchone()[0], 2)

    def cleanup(self):
        if self.runner is not None:
            self.runner.close()
        if self.store.exists():
            with database(self.store) as db:
                rows = [dict(row) for row in db.execute("SELECT backend_id,backend_execution_id,submission_id FROM evaluation_executions")]
            crash_path = self.root / "crash.json"
            if crash_path.exists():
                # The deliberate exit occurs before Core saves this native ID.
                # Clean up that exact test-owned effect even if recovery fails.
                crash = json.loads(crash_path.read_text())
                if not any(row["backend_execution_id"] == crash["native_id"] for row in rows):
                    rows.append({"backend_id": self.backend.backend_id, "backend_execution_id": crash["native_id"],
                                 "submission_id": crash["submission_id"]})
            for row in rows:
                identity = row["backend_execution_id"]
                if identity and re.fullmatch("[0-9a-f]{64}", identity):
                    subprocess.run(["docker", "rm", "--force", identity], capture_output=True, timeout=20, check=False)
                elif identity and row["backend_id"] == self.procedure.backend_id:
                    self.procedure.cancel(identity)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        status = self.procedure.inspect(row["submission_id"], identity)
                        if status["status"] in ("succeeded", "failed", "cancelled", "rejected") and not status["uncertainty"]:
                            break
                        time.sleep(.05)
        if os.environ.get("OPTPILOT_KEEP_BATCH_TESTS") != "1":
            # Frozen resources stay read-only during execution. Only this
            # test-owned tree is made removable after all processes stop.
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)


if __name__ == "__main__":
    unittest.main()
