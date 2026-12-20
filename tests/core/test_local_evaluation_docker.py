"""Real local-controller launch, crash recovery, and cancellation.

These tests exercise the public deployment boundary and actual Docker effects.
Only the intentional controller crash is injected; results and stop evidence
come from the original processes, containers, and Evaluation ledger.
"""

from copy import deepcopy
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
from optpilot._evaluation_executions import read_execution
from optpilot._experiment_store import database
from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import read_evaluation
from optpilot.local_evaluation import (
    inspect_local_deployment, local_evaluation_status, prepare_local_evaluation,
    request_local_evaluation_cancel,
)


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"
WORKER = r'''
import json, os, sys
from pathlib import Path
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.local_evaluation import resume_local_evaluation
root, mode = Path(sys.argv[1]), sys.argv[2]
if mode == 'crash':
    original = DockerExecutionBackend.submit
    def submit(self, submission, request):
        result = original(self, submission, request)
        if submission.startswith('batch:') and result.get('backend_execution_id'):
            with (root / 'native-effect.json').open('w') as stream:
                json.dump({'submission_id': submission, 'native_id': result['backend_execution_id']}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os._exit(91)
        return result
    DockerExecutionBackend.submit = submit
result = resume_local_evaluation(state_dir=root / 'local', run_id='local-real-run')
print(json.dumps(result))
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for real local Evaluation control")
class LocalEvaluationDockerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-local-e2e-")).resolve()
        self.store = self.root / "store"
        self.state = self.root / "local"
        self.run_id = "local-real-run"
        self.children = []
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE)
        self.addCleanup(self.cleanup)
        self.backend = DockerExecutionBackend(self.root / "simulation", resource_store=self.store,
            image_id=self.image, timeout_seconds=180, max_output_bytes=65536)
        adapter = freeze_batch_adapter_program(self.store)

        def compose(path):
            with tempfile.TemporaryDirectory() as temporary:
                source = materialize_resource(self.store, adapter["source"], Path(temporary) / "core")
                shutil.copytree(source, path, dirs_exist_ok=True)

        self.fixture = build_batch_job_shop(self.store, backend_binding=self.backend.binding,
            adapter_program=lambda source: {**adapter, "source": source}, compose_environment=compose)
        self.evaluation = self.fixture["refs"]["evaluation"]
        self.deployment = {"initializationSchema": self.fixture["schemas"]["problem"],
            "functions": {"imageId": self.image, "timeoutSeconds": 30, "maxOutputBytes": 65536}}

    def prepare(self):
        args = {"evaluation_ref": self.evaluation, "runtime": self.fixture["runtime"], "profile": "batch",
                "environment": "job_shop", "deployment": self.deployment, "state_dir": self.state}
        review = inspect_local_deployment(self.store, **args)
        self.assertTrue(review["ready"], review)
        prepare_local_evaluation(self.store, **args, run_id=self.run_id,
                                 expected_deployment_id=review["deployment_id"])
        before = read_evaluation(self.store, self.run_id)
        self.assertIsNone(before["admitted_at"])
        self.assertIsNone(before["procedure_run_id"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)
        # Exact retransmission remains the same allocation and creates no work.
        prepare_local_evaluation(self.store, **args, run_id=self.run_id,
                                 expected_deployment_id=review["deployment_id"])
        self.assertEqual(read_evaluation(self.store, self.run_id), before)

    def worker(self, mode="resume"):
        child = subprocess.Popen([sys.executable, "-c", WORKER, str(self.root), mode],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(child)
        return child

    def collect(self, child, expected=0):
        output, errors = child.communicate(timeout=240)
        self.assertEqual(child.returncode, expected, (output.decode(), errors.decode(), str(self.root)))
        return json.loads(output) if expected == 0 else None

    def status(self):
        return local_evaluation_status(state_dir=self.state, run_id=self.run_id)

    def assert_results(self):
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIsNotNone(status["evaluation"]["sealed_at"])
        self.assertEqual(status["procedure"], {"status": "succeeded", "uncertainty": False})
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute(
                "SELECT result_json FROM evaluation_scores ORDER BY accepted_order")]
            calls = [dict(row) for row in db.execute("SELECT * FROM evaluation_calls ORDER BY rowid")]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 1)
        self.assertEqual([score["value"]["makespan"] for score in scores], [23.0, 18.0])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(json.loads(call["state_json"])["status"] == "succeeded" for call in calls))
        return calls

    def test_approved_launch_freezes_allocation_before_work_and_completes(self):
        self.prepare()
        self.collect(self.worker())
        self.assert_results()
        before = read_evaluation(self.store, self.run_id)
        self.collect(self.worker())
        self.assertEqual(read_evaluation(self.store, self.run_id), before)
        self.assert_results()

    def test_controller_crash_reuses_original_native_execution_and_run(self):
        self.prepare()
        self.collect(self.worker("crash"), expected=91)
        effect = json.loads((self.root / "native-effect.json").read_text())
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIsNone(status["evaluation"]["sealed_at"])
        self.assertIsNone(status["cancel"]["requested_at"])
        original = read_evaluation(self.store, self.run_id)
        # The old Adapter's owner socket closes on process exit. Its lock is
        # released by the real host before the same controller can attach.
        time.sleep(.5)
        self.collect(self.worker())
        calls = self.assert_results()
        recovered = read_evaluation(self.store, self.run_id)
        self.assertEqual(recovered["procedure_run_id"], original["procedure_run_id"])
        with database(self.store) as db:
            rows = list(db.execute("SELECT execution_id,backend_execution_id FROM evaluation_executions WHERE submission_id=?",
                                   (effect["submission_id"],)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], effect["native_id"])
        self.assertTrue(any(rows[0][0] in json.loads(call["execution_ids_json"]) for call in calls))

    def slow_simulation(self):
        environment = deepcopy(self.fixture["documents"]["environment"])
        with tempfile.TemporaryDirectory() as temporary:
            source = materialize_resource(self.store, environment["spec"]["implementation"]["source"],
                                          Path(temporary) / "original")
            staging = Path(temporary) / "slow"
            shutil.copytree(source, staging)
            os.chmod(staging, 0o755)
            (staging / "slow_worker.py").write_text(
                "import runpy, time\ntime.sleep(90)\nrunpy.run_path('worker.py', run_name='__main__')\n")
            environment["spec"]["implementation"]["source"] = freeze_directory(self.store, staging)
        environment["spec"]["config"]["worker_command"] = ["python", "slow_worker.py"]
        env = register_definition(self.store, environment, artifact_id="local-slow-environment")["ref"]
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["environments"]["job_shop"] = env
        self.evaluation = register_definition(self.store, evaluation, artifact_id="local-slow-evaluation")["ref"]

    def test_cancel_waits_for_native_termination_and_full_ledger_cleanup(self):
        self.slow_simulation()
        self.prepare()
        child = self.worker()
        deadline = time.monotonic() + 180
        native = None
        while time.monotonic() < deadline:
            with database(self.store) as db:
                row = db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id LIKE 'batch:%'").fetchone()
            if row:
                execution = read_execution(self.store, row[0])
                native = execution["backend_execution_id"]
                if native and execution["state"]["status"] == "running":
                    break
            if child.poll() is not None:
                self.collect(child)
                self.fail("Controller ended before the slow business call was running")
            time.sleep(.1)
        else:
            self.fail("No actual running business container: " + str(self.root))
        requested = request_local_evaluation_cancel(state_dir=self.state, run_id=self.run_id)
        self.assertIsNotNone(requested["cancel"]["requested_at"])
        self.assertIsNone(requested["cancel"]["settled_at"])
        self.collect(child)
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIsNotNone(status["cancel"]["settled_at"])
        self.assertIsNotNone(status["evaluation"]["sealed_at"])
        self.assertEqual(status["procedure"], {"status": "cancelled", "uncertainty": False})
        observed = subprocess.run(["docker", "inspect", native, "--format", "{{.State.Running}}"],
                                  capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(observed.returncode, 0, observed.stderr)
        self.assertEqual(observed.stdout.strip(), "false")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_connections WHERE termination_confirmed_at IS NULL").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements WHERE status IN ('preparing','running','closing')").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 1)

    def cleanup(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)
        if self.store.exists():
            from optpilot.procedure_runtime import LocalProcedureBackend

            procedure = LocalProcedureBackend(self.state / "providers" / "procedure", resource_store=self.store)
            with database(self.store) as db:
                rows = [dict(row) for row in db.execute("SELECT backend_id,backend_execution_id,submission_id FROM evaluation_executions")]
            effect_path = self.root / "native-effect.json"
            if effect_path.exists():
                effect = json.loads(effect_path.read_text())
                rows.append({"backend_id": self.backend.backend_id, "backend_execution_id": effect["native_id"],
                             "submission_id": effect["submission_id"]})
            for row in rows:
                identity = row["backend_execution_id"]
                if identity and re.fullmatch("[0-9a-f]{64}", identity):
                    subprocess.run(["docker", "rm", "--force", identity], capture_output=True, timeout=20, check=False)
                elif identity and row["backend_id"] == procedure.backend_id:
                    procedure.cancel(identity)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        state = procedure.inspect(row["submission_id"], identity)
                        if state["status"] in ("succeeded", "failed", "cancelled", "rejected") and not state["uncertainty"]:
                            break
                        time.sleep(.05)
        if os.environ.get("OPTPILOT_KEEP_LOCAL_TESTS") != "1":
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)
