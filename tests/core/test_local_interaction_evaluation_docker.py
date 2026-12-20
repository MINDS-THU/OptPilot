"""Opt-in local interactive deployment with actual Candidate Docker effects.

Only the controller crash is injected. Submission identities, program output,
scores, cancellation and cleanup are observed from the original providers.
"""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from _interaction_real_fixture import METERED_START_PROCEDURE, build_interactive_job_shop
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER, MAX_SCORE_STDIN_BYTES
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_store import read_json
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import read_evaluation
from optpilot.local_evaluation import (
    inspect_local_deployment, local_evaluation_status, prepare_local_evaluation,
    request_local_evaluation_cancel,
)
from optpilot.procedure_runtime import LocalProcedureBackend


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"
WORKER = r'''
import json, os, sys
from pathlib import Path
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.local_evaluation import resume_local_evaluation
root, mode = Path(sys.argv[1]), sys.argv[2]
if mode == 'crash':
    original = CandidateDockerBackend.submit
    def submit(self, submission, request):
        result = original(self, submission, request)
        if result.get('backend_execution_id'):
            with (root / 'candidate-effect.json').open('w') as stream:
                json.dump({'submission_id': submission, 'native_id': result['backend_execution_id']}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os._exit(93)
        return result
    CandidateDockerBackend.submit = submit
print(json.dumps(resume_local_evaluation(state_dir=root / 'local', run_id='local-interaction-run')))
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for real local interaction")
class LocalInteractionEvaluationDockerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-local-interaction-e2e-")).resolve()
        self.store, self.state = self.root / "store", self.root / "local"
        self.children = []
        self.run_id = "local-interaction-run"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE)
        self.addCleanup(self.cleanup)
        self.candidate = CandidateDockerBackend(self.root / "candidate-original", resource_store=self.store,
            image_id=self.image, timeout_seconds=600)
        self.fixture = build_interactive_job_shop(self.store, candidate_backend_binding=self.candidate.binding)
        self.ref = self.fixture["refs"]["evaluation"]
        self.deployment = {"initializationSchema": self.fixture["initialization_schema"], "functions": {
            "imageId": self.image, "timeoutSeconds": 30, "maxOutputBytes": 65536}, "candidate": {
                "imageId": self.image, "timeoutSeconds": 600, "maxLineBytes": 1048576,
                "maxStderrBytes": 65536, "maxMessages": 100000, "maxJournalBytes": 67108864}}

    def prepare(self):
        args = {"evaluation_ref": self.ref, "runtime": self.fixture["runtime"], "profile": "interaction",
                "environment": "factory", "deployment": self.deployment, "state_dir": self.state}
        review = inspect_local_deployment(self.store, **args)
        self.assertTrue(review["ready"], review)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 0)
        prepare_local_evaluation(self.store, **args, run_id=self.run_id,
                                 expected_deployment_id=review["deployment_id"])
        before = read_evaluation(self.store, self.run_id)
        self.assertIsNone(before["admitted_at"])
        self.assertEqual(before["runtime"], self.fixture["runtime"]["spec"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)
        prepare_local_evaluation(self.store, **args, run_id=self.run_id,
                                 expected_deployment_id=review["deployment_id"])
        self.assertEqual(read_evaluation(self.store, self.run_id), before)

    def worker(self, mode="resume"):
        output = (self.root / ("worker-" + str(len(self.children)) + ".log")).open("w+b")
        child = subprocess.Popen([sys.executable, "-c", WORKER, str(self.root), mode],
                                 stdout=output, stderr=subprocess.STDOUT)
        self.children.append((child, output))
        return child

    def collect(self, child, expected=0):
        child.wait(timeout=540)
        stream = next(stream for process, stream in self.children if process is child)
        stream.seek(0)
        output = stream.read().decode()
        self.assertEqual(child.returncode, expected, output + " workspace=" + str(self.root))
        return json.loads(output) if expected == 0 else None

    def status(self):
        return local_evaluation_status(state_dir=self.state, run_id=self.run_id)

    def assert_results(self):
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIsNotNone(status["evaluation"]["sealed_at"])
        self.assertEqual(status["procedure"], {"status": "succeeded", "uncertainty": False})
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            score_resolutions = [json.loads(row[0]) for row in db.execute(
                "SELECT resolution_json FROM evaluation_computations WHERE purpose='score'")]
            calls = [json.loads(row[0]) for row in db.execute("SELECT state_json FROM evaluation_calls")]
            requests = [dict(row) for row in db.execute("SELECT * FROM evaluation_system_requests")]
            outputs = [read_json(db, row[0]) for row in db.execute(
                "SELECT envelope_blob FROM evaluation_program_messages WHERE direction='inbound' ORDER BY sequence")]
            executions = [dict(row) for row in db.execute(
                "SELECT * FROM evaluation_executions WHERE backend_id=?", (self.candidate.backend_id,))]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT status FROM evaluation_measurements").fetchone()[0], "completed")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_candidate_runs WHERE closed_at IS NULL").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_connections WHERE termination_confirmed_at IS NULL").fetchone()[0], 0)
        self.assertEqual([score["value"] for score in scores], [{"makespan": 4, "completed": 2}])
        self.assertEqual(len(score_resolutions), 1)
        resolution = score_resolutions[0]
        self.assertEqual(resolution["limits"]["max_input_bytes"], MAX_SCORE_STDIN_BYTES)
        self.assertEqual(resolution["prepared"]["request"]["stdin_profile"], "score")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["status"] == "succeeded" and not call["uncertainty"] for call in calls))
        self.assertEqual({request["request_id"] for request in requests}, {"dispatch:J17", "dispatch:J18"})
        self.assertTrue(all(request["state"] == "closed" and request["reason"] == "answered" for request in requests))
        self.assertEqual([entry["payload"]["submission_id"] for entry in outputs], ["speed", "dispatch-J18", "dispatch-J17"])
        self.assertEqual(len(executions), 1)
        self.assertEqual(json.loads(executions[0]["state_json"])["status"], "succeeded")
        return executions[0]

    def test_approved_interactive_run_completes_real_requests_and_proactive_call(self):
        self.prepare()
        self.collect(self.worker())
        self.assert_results()
        before = read_evaluation(self.store, self.run_id)
        self.collect(self.worker())
        self.assertEqual(read_evaluation(self.store, self.run_id), before)

    def test_native_program_and_function_share_two_start_budget(self):
        self.candidate = CandidateDockerBackend(self.root / "candidate-counted", resource_store=self.store,
            image_id=self.image, timeout_seconds=600, meter_execution_count=True)
        self.fixture["runtime"]["spec"]["backends"]["candidate"] = self.candidate.binding(self.store)
        for provider in ("candidate", "functions"):
            self.deployment[provider]["meterExecutionCount"] = True
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["budget"]["limits"] = [{"meter": EXECUTION_COUNT_METER, "enforcement": mode, "limit": 2}
                                                  for mode in ("admission", "hard")]
        source = self.root / "procedure-source"
        source.mkdir()
        (source / "procedure.py").write_text(METERED_START_PROCEDURE)
        evaluation["spec"]["procedure"]["source"] = freeze_directory(self.store, source)
        self.ref = register_definition(self.store, evaluation, artifact_id="local-interaction-count-smoke")["ref"]
        self.prepare()
        self.collect(self.worker())
        status = self.status()
        self.assertIsNotNone(status["evaluation"]["sealed_at"], status)
        self.assertEqual(status["procedure"], {"status": "succeeded", "uncertainty": False})
        manifest = json.loads((self.state / "launch.json").read_bytes())
        functions = DockerExecutionBackend(**manifest["bindings"]["functions"]["config"])
        counts = []
        for backend in (functions, self.candidate):
            with backend.journal.database() as db:
                rows = db.execute("SELECT submission, json_extract(data,'$.container_id') FROM jobs").fetchall()
            self.assertEqual(len(rows), 1)
            submission, native_id = rows[0]
            self.assertIsNotNone(native_id)
            costs = backend.budget_usage(submission, native_id)
            self.assertEqual([cost["amount"] for cost in costs], [1])
            counts.append((native_id, costs[0]["cost_id"]))
        self.assertEqual(len({native for native, _ in counts}), 2)
        self.assertEqual(len({cost for _, cost in counts}), 2)
        self.assertEqual(usage_total(self.store, self.run_id, EXECUTION_COUNT_METER)["amount"], 2)
        self.assertEqual(usage_total(self.store, self.run_id, EXECUTION_COUNT_METER, participant="controller")["amount"], 1)

    def test_controller_exit_after_native_candidate_submit_recovers_original_execution(self):
        self.prepare()
        self.collect(self.worker("crash"), expected=93)
        effect = json.loads((self.root / "candidate-effect.json").read_text())
        original = read_evaluation(self.store, self.run_id)
        self.assertIsNone(self.status()["evaluation"]["sealed_at"])
        self.assertFalse(self.status()["controller"]["active"])
        # An actual host inherits the controller lock; wait for its own exit
        # before opening the same persisted provider rather than inventing one.
        lock = self.state / "controller-state" / "adapter" / ".host.lock"
        import fcntl
        deadline = time.monotonic() + 15
        with lock.open("rb") as stream:
            while True:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.fail("Original callback host did not release its ownership after controller loss")
                    time.sleep(.05)
        self.collect(self.worker())
        execution = self.assert_results()
        self.assertEqual(execution["submission_id"], effect["submission_id"])
        self.assertEqual(execution["backend_execution_id"], effect["native_id"])
        self.assertEqual(read_evaluation(self.store, self.run_id)["procedure_run_id"], original["procedure_run_id"])

    def slow_candidate(self):
        candidate = deepcopy(self.fixture["documents"]["candidate"])
        program = candidate["spec"]["implementations"][0]["bindings"]["controller"]["program"]
        with tempfile.TemporaryDirectory() as temporary:
            original = materialize_resource(self.store, program["source"], Path(temporary) / "original")
            staging = Path(temporary) / "slow"
            shutil.copytree(original, staging)
            os.chmod(staging, 0o755)
            (staging / "slow.py").write_text("import runpy,time\ntime.sleep(180)\nrunpy.run_path('controller.py',run_name='__main__')\n")
            program["source"] = freeze_directory(self.store, staging)
        program["command"] = ["python3", "slow.py"]
        ref = register_definition(self.store, candidate, artifact_id="local-interaction-slow-candidate")["ref"]
        evaluation = deepcopy(self.fixture["documents"]["evaluation"])
        evaluation["spec"]["participants"]["controller"] = ref
        self.ref = register_definition(self.store, evaluation, artifact_id="local-interaction-cancel")["ref"]

    def test_cancel_waits_for_original_candidate_and_measurement_cleanup(self):
        self.slow_candidate()
        self.prepare()
        child = self.worker()
        deadline = time.monotonic() + 240
        execution = None
        while time.monotonic() < deadline:
            with database(self.store) as db:
                row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=?", (self.candidate.backend_id,)).fetchone()
                measurement = db.execute("SELECT status FROM evaluation_measurements").fetchone()
            if row:
                execution = read_execution(self.store, row[0])
                if execution["backend_execution_id"] and execution["state"]["status"] == "running" and measurement and measurement[0] == "running":
                    break
            if child.poll() is not None:
                self.collect(child)
                self.fail("Local interaction stopped before the actual Candidate and measurement were running")
            time.sleep(.1)
        else:
            self.fail("Candidate never reached running measurement: " + str(self.root))
        requested = request_local_evaluation_cancel(state_dir=self.state, run_id=self.run_id)
        self.assertIsNotNone(requested["cancel"]["requested_at"])
        self.assertIsNone(requested["cancel"]["settled_at"])
        self.collect(child)
        status = self.status()
        self.assertIsNotNone(status["cancel"]["settled_at"])
        self.assertIsNotNone(status["evaluation"]["sealed_at"])
        self.assertEqual(status["procedure"], {"status": "cancelled", "uncertainty": False})
        native = self.candidate.inspect(execution["submission_id"], execution["backend_execution_id"])
        self.assertEqual(native["status"], "cancelled")
        self.assertFalse(native["uncertainty"])
        self.assertTrue(native["native"]["guardian"]["sandbox_empty"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_connections WHERE termination_confirmed_at IS NULL").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements WHERE status IN ('preparing','running','closing')").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_candidate_runs WHERE closed_at IS NULL").fetchone()[0], 0)

    def cleanup(self):
        for child, stream in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
            stream.close()
        if self.store.exists():
            procedure = LocalProcedureBackend(self.state / "providers" / "procedure", resource_store=self.store)
            with database(self.store) as db:
                rows = list(db.execute("SELECT backend_execution_id,submission_id FROM evaluation_executions WHERE backend_id=?", (procedure.backend_id,)))
            for identity, submission in rows:
                if not identity:
                    identity = procedure.inspect(submission).get("backend_execution_id")
                if identity:
                    procedure.cancel(identity)
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        state = procedure.inspect(submission, identity)
                        if state["status"] in {"succeeded", "failed", "cancelled", "rejected"} and not state["uncertainty"]:
                            break
                        time.sleep(.05)
                    else:
                        self.fail("Procedure cleanup remains unconfirmed: " + identity)
            manifest = self.state / "launch.json"
            functions = None
            if manifest.is_file():
                config = json.loads(manifest.read_bytes())["bindings"]["functions"]["config"]
                functions = DockerExecutionBackend(**config)
            for backend in (functions, getattr(self, "candidate", None)):
                if backend is None:
                    continue
                with backend.journal.database() as db:
                    submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
                for submission in submissions:
                    job = backend.journal.read(submission)
                    target = job["container_id"] or job["name"]
                    backend._command(["container", "rm", "--force", target])
                    absent = backend._command(["container", "inspect", target])
                    error = absent.stderr.decode() if isinstance(absent.stderr, bytes) else absent.stderr
                    self.assertNotEqual(absent.returncode, 0, target)
                    self.assertIn("No such", error, target)
        if os.environ.get("OPTPILOT_KEEP_LOCAL_INTERACTION_TESTS") != "1":
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)
