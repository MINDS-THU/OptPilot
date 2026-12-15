"""Opt-in real Callback Environment, Task FunctionRefs and Candidate channel."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from _reward_stop_real_fixture import build_reward_stop_job_shop
import test_interaction_evaluation_docker as baseline
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import _read_request
from optpilot._evaluation_schedules import read_scheduled_computation
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_store import read_definition, validate_runtime_settings


class RewardStopFixtureTests(unittest.TestCase):
    def test_fixture_registers_fixed_definitions_and_recipient(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "store"
            candidates = CandidateDockerBackend(root / "candidates", resource_store=store, image_id=baseline.IMAGE)
            fixture = build_reward_stop_job_shop(store, candidate_backend_binding=candidates.binding)
            self.assertTrue(validate_runtime_settings(store, fixture["runtime"], fixture["evaluation"]).valid)
            definition = read_definition(store, fixture["evaluation"])["document"]["spec"]
            options = definition["procedure_options"]
            task = read_definition(store, options["task"])["document"]["spec"]
            self.assertEqual(task["reward"]["recipients"], ["dispatching"])
            self.assertEqual(len(options["initial"]["jobs"]), 1)


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual Reward/Stop")
class RewardStopEvaluationDockerTests(unittest.TestCase):
    providers = baseline.InteractionEvaluationDockerTests.providers
    open = baseline.InteractionEvaluationDockerTests.open
    finish = baseline.InteractionEvaluationDockerTests.finish
    cleanup = baseline.InteractionEvaluationDockerTests.cleanup

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-reward-stop-e2e-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.functions, self.candidates, self.procedure = self.providers()

    def run_scenario(self, *, fail_final):
        fixture = build_reward_stop_job_shop(self.store, candidate_backend_binding=self.candidates.binding, fail_final=fail_final)
        self.launch = {**fixture, "run_id": "real-reward-stop-evaluation", "image": self.image}
        (self.root / "launch.json").write_text(json.dumps(self.launch))
        self.open()
        result = self.finish()
        self.assertIsNotNone(result["run"]["sealed_at"])
        self.assertEqual(result["blockers"], [])

        with database(self.store) as db:
            measurement, = [dict(row) for row in db.execute("SELECT * FROM evaluation_measurements")]
            connection, = [dict(row) for row in db.execute("SELECT * FROM evaluation_connections")]
            actors = {row["binding"]: row["run_id"] for row in db.execute(
                "SELECT binding,run_id FROM evaluation_actors WHERE role='candidate'")}
            actor_states = [json.loads(row[0])["status"] for row in db.execute("SELECT state_json FROM evaluation_actors")]
            computations = [dict(row) for row in db.execute("SELECT * FROM evaluation_computations "
                "WHERE purpose IN ('task_reward','task_stop') ORDER BY rowid")]
            records = {row["record_id"]: read_json(db, row["envelope_blob"])["payload"] for row in db.execute(
                "SELECT * FROM evaluation_message_records WHERE payload_type='event'")}
            outbound = {binding: [read_json(db, row[0]) for row in db.execute(
                "SELECT envelope_blob FROM evaluation_program_messages WHERE direction='outbound' AND actor_run_id=? ORDER BY sequence", (actor,))]
                for binding, actor in actors.items()}
            submissions = [row[0] for row in db.execute("SELECT submission_id FROM evaluation_calls")]
            native = [row[0] for row in db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=?",
                                                  (self.candidates.backend_id,))]
            services = [_read_request(db, row[0]) for row in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE channel='service' ORDER BY rowid")]
            failures = [read_json(db, row[0]) for row in db.execute(
                "SELECT evidence_blob FROM evaluation_evidence_issues WHERE kind='scheduled_computation_failed'")]
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]

        self.assertEqual(measurement["closing_reason"], "task_stop")
        self.assertEqual(measurement["status"], "failed" if fail_final else "completed")
        self.assertEqual(submissions, ["dispatch-J17"])
        self.assertEqual(set(actors), {"controller", "observer"})
        self.assertEqual(actor_states, ["succeeded"] * 3)
        effects = [read_scheduled_computation(self.store, row["computation_id"]) for row in computations]
        stop, = [effect for effect in effects if effect["proof"]["slot"] == "stop"]
        self.assertEqual(stop["outcome"], "stop")
        stop_event = records[stop["proof"]["trigger"]["record_id"]]
        self.assertEqual((stop_event["event"], stop_event["data"]["job"]), ("job_completed", "J17"))
        rewards = [effect for effect in effects if effect["proof"]["slot"] == "reward"]
        self.assertEqual([effect["proof"]["trigger"]["kind"] for effect in rewards], ["start", "record", "end"])
        self.assertEqual([effect["proof"]["decision"] for effect in rewards], ["dispatching"] * 3)
        self.assertEqual(records[rewards[1]["proof"]["trigger"]["record_id"]]["event"], "temperature")
        self.assertEqual(rewards[0]["proof"]["read_at"], json.loads(measurement["start_json"]))
        self.assertEqual(rewards[2]["proof"]["read_at"], json.loads(measurement["end_json"]))
        self.assertEqual([effect["outcome"] for effect in rewards], ["reward", "reward", "failed" if fail_final else "reward"])
        if fail_final:
            failure, = failures
            self.assertEqual(failure["computation_id"], rewards[2]["computation_id"])
            self.assertEqual(failure["error"]["kind"], "invalid_reward_result")
            self.assertEqual(scores, [])
        else:
            self.assertEqual(failures, [])
            score, = scores
            self.assertEqual((score["status"], score["value"]), ("complete", {"makespan": 8, "completed": 1}))

        expected = [[False, {"temperatures": []}], [False, {"temperatures": [21]}]]
        if not fail_final:
            expected.append([True, {"temperatures": [21]}])
        actual = []
        for binding, envelopes in outbound.items():
            end, = [item for item in envelopes if item["payload"]["type"] == "measurement_ended"]
            self.assertEqual(end["payload"]["measurement_id"], measurement["measurement_id"])
            messages = [item for item in envelopes if item["payload"]["type"] == "reward"]
            self.assertTrue(all(item["sequence"] < end["sequence"] for item in messages))
            self.assertTrue(all(item["payload"]["measurement_id"] == measurement["measurement_id"]
                                and item["payload"]["decision"] == "dispatching" for item in messages))
            actual.extend([item["payload"]["final"], item["payload"]["data"]] for item in messages)
            if binding == "observer":
                self.assertEqual(messages, [])
        self.assertEqual(actual, expected)
        self.assertNotIn("hidden-J17", json.dumps(outbound))
        # Terminal results carry a receipt emitted by each isolated program
        # after it reads the end envelope and validates all preceding rewards.
        receipts = {}
        for identity in native:
            execution = read_execution(self.store, identity)
            self.assertEqual(execution["state"]["status"], "succeeded")
            self.assertEqual(execution["result"]["value"]["exit_code"], 0)
            receipt, = [json.loads(line.removeprefix("reward-stop received "))
                        for line in execution["result"]["value"]["stderr"].splitlines()
                        if line.startswith("reward-stop received ")]
            receipts[receipt["receives_reward"]] = receipt["rewards"]
        self.assertEqual(len(native), 2)
        self.assertEqual(receipts, {True: expected, False: []})

        self.assertNotIn("end_measurement", [row["method"] for row in services])
        terminal_status, = [row for row in services if row["method"] == "get_measurement"
            and row["terminal"]["value"]["status"] == measurement["status"]]
        extra_advance, = [row for row in services if row["method"] == "advance_system"
                          and row["params"]["until"] == {"seconds": 1}]
        close, = [row for row in services if row["method"] == "close_system"]
        self.assertEqual(extra_advance["terminal"]["outcome"], "ok")
        self.assertEqual(close["terminal"]["value"]["terminated"], True)
        self.assertLessEqual(terminal_status["terminal_at"], extra_advance["accepted_at"])
        self.assertLessEqual(extra_advance["terminal_at"], close["accepted_at"])
        self.assertLessEqual(close["accepted_at"], connection["termination_confirmed_at"])

    def test_recipient_consumes_start_event_and_final_reward_before_task_stop_end(self):
        self.run_scenario(fail_final=False)

    def test_invalid_final_reward_fails_measurement_without_delivering_fake_reward(self):
        self.run_scenario(fail_final=True)
