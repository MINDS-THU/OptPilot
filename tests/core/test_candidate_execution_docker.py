"""Real manager observations retain a guardian's actual program end."""

from copy import deepcopy
import os
import time
import unittest
from unittest.mock import patch

import test_evaluation_measurements as fixtures
from test_docker_execution_backend_real import IMAGE
from optpilot._candidate_execution import CandidateExecutionManager
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_wall_time import observe_wall_time_program_end, read_wall_time, read_wall_time_program_ends
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "opt-in actual Candidate Docker manager")
class CandidateExecutionDockerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.EvaluationMeasurementTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.root = self.fixture.fixture.root
        source = self.root / "ending-candidate"
        source.mkdir()
        (source / "main.py").write_text(
            "import json,sys\nassert json.loads(sys.stdin.readline())['payload']['role'] == 'candidate'\n",
            encoding="utf8")
        program = {"source": freeze_directory(self.store, source), "command": ["python3", "main.py"],
                   "options_schema": {"type": "null"}}
        candidate = deepcopy(self.fixture.candidate_doc)
        candidate["spec"]["implementations"][0]["bindings"] = {
            "program": {"kind": "program", "decisions": ["choose"], "program": program, "options": None}}
        self.candidate = self.fixture.save(candidate, "ending-candidate")
        evaluation = deepcopy(self.fixture.evaluation_doc)
        evaluation["spec"]["participants"] = {"participant": self.candidate}
        self.evaluation = self.fixture.save(evaluation, "ending-candidate-evaluation")
        self.backend = CandidateDockerBackend(self.root / "ending-provider", resource_store=self.store,
            image_id=os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE), timeout_seconds=30)
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": self.backend.binding(self.store)},
            "participants": {"participant": {"candidate": "candidate"}}})
        self.run = allocate_evaluation(self.store, self.evaluation, runtime, run_id="ending-program")["id"]
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        admitted = admit_evaluation(self.store, self.run, resolution={})
        self.params = {"participant": "participant", "candidate": self.candidate, "task": self.fixture.task}
        self.request = accept_request(self.store, channel="service", scope_id=admitted["procedure_run_id"],
            actor_run_id=admitted["procedure_run_id"], evaluation_run_id=self.run,
            request_id="start", method="start_candidate", params=self.params)["journal_id"]
        self.addCleanup(self.remove_native)

    def remove_native(self):
        with self.backend.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            native = self.backend._inspect_container(self.backend.journal.read(submission))
            if native is not None:
                result = self.backend._command(["container", "rm", "--force", native["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)
                result = self.backend._command(["container", "inspect", native["Id"]])
                self.assertNotEqual(result.returncode, 0, "Test container remained after removal.")

    def test_real_end_is_recorded_once_without_ending_evaluation_scope(self):
        committed = []

        class ControllerExit(RuntimeError):
            pass

        def interrupted(store, run_id, execution):
            if execution["state"]["status"] == "succeeded" and not execution["state"]["uncertainty"]:
                committed.append(execution)
                raise ControllerExit("Exit after saving native termination, before its end receipt.")
            return observe_wall_time_program_end(store, run_id, execution)

        with patch("optpilot._evaluation_wall_time.observe_wall_time_program_end", side_effect=interrupted):
            with self.assertRaises(ControllerExit):
                candidate = self.manager.start_candidate(self.request, self.params)
                actor = candidate["bindings"]["program"]
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    execution = self.manager.observe(actor)
                    self.assertNotEqual(execution["state"]["status"], "failed", execution["state"])
                    time.sleep(.1)
                self.fail("Candidate guardian did not confirm termination.")
        self.assertEqual(read_wall_time_program_ends(self.store, self.run), [])
        reopened = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        candidate = reopened.start_candidate(self.request, self.params)
        actor = candidate["bindings"]["program"]
        state = reopened.observe(actor)
        self.assertEqual(state["state"]["status"], "succeeded")
        ends = read_wall_time_program_ends(self.store, self.run, participant="participant")
        self.assertEqual(len(ends), 1)
        execution = read_execution(self.store, ends[0]["execution_id"])
        guardian = execution["state"]["native"]["guardian"]
        self.assertEqual(ends[0]["actual_ended_at"], guardian["ended_at"])
        self.assertLessEqual(ends[0]["actual_ended_at"], ends[0]["confirmed_at"])
        self.assertEqual(ends[0]["confirmed_at"], committed[0]["updated_at"])
        self.assertEqual(ends[0]["evidence"]["backend_execution_id"], execution["backend_execution_id"])
        self.assertEqual(ends[0]["evidence"]["program_run_id"], actor)
        self.assertIsNone(read_wall_time(self.store, self.run)["evaluation_inactive_observed_at"])
        reopened.observe(actor)
        self.assertEqual(read_wall_time_program_ends(self.store, self.run), ends)
