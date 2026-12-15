"""Actor/direction identity, immutable replay, ownership and concurrent outboxes."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import unittest

import test_evaluation_system_requests as fixtures
from optpilot._evaluation_program_messages import (
    _append_program_message, _can_deliver_program, _read_program_message,
    append_program_message, read_program_messages, record_program_message,
)
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._experiment_store import database, transaction


class EvaluationProgramMessagesTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationSystemRequestsTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor

    def receive(self, identity="in-1", sequence=1, payload=None, at=12):
        return record_program_message(self.store, self.actor, "inbound", {
            "message_id": identity, "sequence": sequence,
            "payload": {"type": "resume", "after_sequence": 0} if payload is None else payload}, at=at)

    def messages(self, direction="outbound", **kwargs):
        return read_program_messages(self.store, self.actor, direction=direction, **kwargs)

    def observe(self, identity="observation-1", data=None):
        self.f.request()
        self.f.assign()
        handle = self.f.handle()["handle"]
        return append_program_message(self.store, self.actor, identity, {
            "type": "observation", "measurement_id": self.f.measurement["measurement_id"], "decision": "choose",
            "observation_id": identity, "phase": "initial", "available": True, "data": data,
            "reply_handle": handle, "operation": "work"}, at=15)

    def test_inbound_and_outbound_identities_are_separate_and_reopen_replays_exact(self):
        saved = self.receive(identity="started")
        self.assertEqual(self.receive(identity="started", at=0), saved)
        self.assertEqual(self.messages("inbound"), [saved])
        self.assertEqual(len(self.messages()), 2)
        with database(self.store) as db:
            self.assertEqual(_read_program_message(db, self.actor, "inbound", "started"), saved)

    def test_content_and_sequence_conflicts_commit_evidence(self):
        original = self.receive()
        for kwargs in ({"payload": {"type": "resume", "after_sequence": 1}}, {"identity": "other"}):
            with self.assertRaises(IdentityConflict) as caught:
                self.receive(**kwargs)
            self.assertIsNotNone(caught.exception.issue_id)
        self.assertEqual(self.messages("inbound"), [original])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_evidence_issues WHERE kind='program_message_identity_conflict'").fetchone()[0], 2)

    def test_json_true_and_one_are_distinct_immutable_business_content(self):
        payload = {"type": "submit_value", "submission_id": "s", "measurement_id": self.f.measurement["measurement_id"],
                   "decision": "choose", "operation": "work", "value": 1}
        self.receive(payload=payload)
        with self.assertRaises(IdentityConflict):
            self.receive(payload={**payload, "value": True})

    def test_sequence_gaps_backwards_time_and_wrong_direction_are_rejected(self):
        for kwargs in ({"sequence": 2}, {"sequence": 10**100}, {"at": 0}):
            with self.assertRaises(ValueError):
                self.receive(**kwargs)
        with self.assertRaises(ValueError):
            record_program_message(self.store, self.actor, "outbound", {"message_id": "wrong", "sequence": 3,
                "payload": {"type": "resume", "after_sequence": 0}}, at=12)
        self.assertEqual(self.messages("inbound"), [])

    def test_parallel_duplicate_inbound_and_outbound_are_single(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            received = list(pool.map(lambda _: self.receive(), range(4)))
            delivered = list(pool.map(lambda _: append_program_message(self.store, self.actor, "bad-interface", {
                "type": "interface_error", "related_message_id": "in-1", "code": "unsupported"}, at=12), range(4)))
        self.assertTrue(all(item == received[0] for item in received))
        self.assertTrue(all(item == delivered[0] for item in delivered))
        self.assertEqual(len(self.messages()), 3)

    def test_measurement_owner_and_fixed_context_checked_before_append(self):
        payload = {"type": "measurement_started", "measurement_id": self.f.f.fixture.run, "decisions": ["choose"], "context": None}
        with self.assertRaises(ValueError):
            append_program_message(self.store, self.actor, "wrong-measurement", payload, at=12)
        payload["measurement_id"] = self.f.measurement["measurement_id"]
        payload["context"] = {"raw_secret": 7}
        with self.assertRaises(ValueError):
            append_program_message(self.store, self.actor, "wrong-context", payload, at=12)
        self.assertEqual(len(self.messages()), 2)

    def test_fixed_observation_contains_only_declared_payload_and_retry_retains_original(self):
        observation = self.observe(data=0)
        envelope = observation["envelope"]
        self.assertEqual(envelope["payload"]["data"], 0)
        self.assertNotIn("system_id", envelope)
        self.assertNotIn("request_id", envelope["payload"])
        self.assertNotIn("position", envelope)
        self.assertEqual(record_program_message(self.store, self.actor, "outbound", envelope, at=0), observation)
        self.assertEqual(self.messages(after_sequence=2, limit=1), [observation])

    def test_observation_delivery_cannot_predate_its_reply_allocation(self):
        self.f.request()
        self.f.assign()
        with self.assertRaises(ValueError):
            append_program_message(self.store, self.actor, "early", {
                "type": "observation", "measurement_id": self.f.measurement["measurement_id"], "decision": "choose",
                "observation_id": "early", "phase": "initial", "available": True, "data": None,
                "reply_handle": self.f.handle()["handle"], "operation": "work"}, at=12)
        self.assertEqual(len(self.messages()), 2)

    def test_closed_candidate_retains_exact_replay_and_refuses_new_delivery(self):
        original = self.f.start
        begin_candidate_close(self.store, self.f.f.candidate_run, at=12)
        with database(self.store) as db:
            self.assertFalse(_can_deliver_program(db, self.actor))
        self.assertEqual(record_program_message(self.store, self.actor, "outbound", original["envelope"], at=0), original)
        with self.assertRaises(ValueError):
            append_program_message(self.store, self.actor, "error", {"type": "interface_error", "related_message_id": "id", "code": "unsupported"}, at=13)
        # Received bytes remain evidence; no call authority is granted here.
        received = self.receive(at=13)
        self.assertEqual(self.messages("inbound"), [received])

    def test_envelope_and_owning_receipt_rollback_together(self):
        with self.assertRaisesRegex(RuntimeError, "crash"):
            with database(self.store) as db, transaction(db):
                _append_program_message(db, self.actor, "atomic", {"type": "interface_error", "related_message_id": "id", "code": "unsupported"}, at=12)
                raise RuntimeError("crash")
        self.assertEqual(len(self.messages()), 2)
        with patch("optpilot._evaluation_program_messages.put_json", side_effect=RuntimeError("blob failure")):
            with self.assertRaisesRegex(RuntimeError, "blob failure"):
                self.receive()
        self.assertEqual(self.messages("inbound"), [])

    def test_managed_binding_and_procedure_have_no_candidate_channel(self):
        for actor in (self.f.f.procedure, self.f.f.fixture.run):
            with self.assertRaises(ValueError):
                read_program_messages(self.store, actor, direction="outbound")
