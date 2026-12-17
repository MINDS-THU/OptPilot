"""Wire authorization is separate from immutable Candidate channel evidence."""

import unittest

import test_evaluation_program_messages as fixtures
from optpilot._candidate_delivery import authorized_program_input
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._evaluation_program_messages import append_program_message, read_program_messages
from optpilot._evaluation_system_requests import ingest_system_request


class CandidateDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationProgramMessagesTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor

    def test_live_observation_is_exact_original_envelope(self):
        original = self.f.observe(data={"permitted": 17})
        self.assertEqual(authorized_program_input(self.store, self.actor, original["message_id"]), original["envelope"])

    def test_closed_request_is_retained_but_cannot_be_delivered_again(self):
        original = self.f.observe(data={"permitted": 17})
        record = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=18)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=18)
        self.assertIsNone(authorized_program_input(self.store, self.actor, original["message_id"]))
        self.assertEqual(read_program_messages(self.store, self.actor, direction="outbound")[-1], original)
        notice = append_program_message(self.store, self.actor, "revoked", {
            "type": "reply_revoked", "measurement_id": self.f.f.measurement["measurement_id"],
            "reply_handle": original["envelope"]["payload"]["reply_handle"]}, at=19)
        replay = authorized_program_input(self.store, self.actor, "revoked")
        self.assertEqual(replay, notice["envelope"])
        self.assertEqual(replay["sequence"], original["sequence"] + 1)

    def test_candidate_close_prevents_even_saved_context_delivery(self):
        original = read_program_messages(self.store, self.actor, direction="outbound")[-1]
        begin_candidate_close(self.store, self.f.f.f.candidate_run, at=15)
        self.assertIsNone(authorized_program_input(self.store, self.actor, original["message_id"]))
        self.assertEqual(read_program_messages(self.store, self.actor, direction="outbound")[-1], original)

    def test_different_actor_cannot_replay_known_message_id(self):
        self.f.observe()
        with self.assertRaises(ValueError):
            authorized_program_input(self.store, "another-actor", "observation-1")


if __name__ == "__main__":
    unittest.main()
