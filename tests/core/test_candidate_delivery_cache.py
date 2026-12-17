"""Confirmed historical delivery receipts avoid native I/O on exact retry."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

import test_candidate_runtime as fixtures
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.sdk.candidate_protocol import encode_json


@contextmanager
def no_native(provider):
    with ExitStack() as stack:
        calls = [stack.enter_context(patch.object(provider, name, side_effect=AssertionError("Unexpected native I/O: " + name)))
                 for name in ("_connect", "_inspect_container", "_rpc", "_command")]
        yield
        for call in calls:
            call.assert_not_called()


@unittest.skipUnless(os.name == "posix", "Candidate native authority requires POSIX")
class CandidateDeliveryCacheTests(unittest.TestCase):
    setUp = fixtures.CandidateRuntimeTests.setUp
    ready = fixtures.CandidateRuntimeTests.ready

    def admit(self):
        self.backend.journal.admit("original", self.ready(), {"container_id": "native"})
        return {"message_id": "error", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}

    @staticmethod
    def receipt(envelope, phase="sent", replay_id=None):
        return {"message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": phase,
                **({"replay_id": replay_id} if replay_id is not None else {})}

    @staticmethod
    def deliver(provider, envelope, replay_id=None):
        if replay_id is None:
            return provider.deliver_input("original", envelope)
        return provider.replay_input("original", envelope, replay_id=replay_id)

    def test_confirmed_original_and_attempt_retry_cache_survives_reopen(self):
        envelope = self.admit()
        for replay_id in (None, "attempt"):
            sent = self.receipt(envelope, replay_id=replay_id)
            with self.subTest(replay_id=replay_id), patch.object(self.backend, "_connect"), \
                 patch.object(self.backend, "_inspect_container"), patch.object(self.backend, "_rpc", return_value=sent) as rpc:
                self.assertEqual(self.deliver(self.backend, envelope, replay_id), sent)
                rpc.assert_called_once()
            # No live container or daemon is required to return this past write.
            for provider in (self.backend, CandidateDockerBackend(**self.backend.config)):
                with no_native(provider):
                    self.assertEqual(self.deliver(provider, envelope, replay_id), sent)

    def test_new_attempt_never_borrows_normal_or_other_attempt_sent(self):
        envelope = self.admit()
        self.backend.channel.save("original", "outbound", envelope, self.receipt(envelope))
        self.backend.channel.save_replay("original", "old", envelope, self.receipt(envelope, replay_id="old"))
        queued = self.receipt(envelope, "queued", "new")
        with patch.object(self.backend, "_connect") as connect, patch.object(self.backend, "_inspect_container") as inspect, \
             patch.object(self.backend, "_rpc", return_value=queued) as rpc:
            self.assertEqual(self.backend.replay_input("original", envelope, replay_id="new"), queued)
        connect.assert_called_once()
        inspect.assert_called_once()
        self.assertEqual(rpc.call_args.args[1:], ("replay", {"replay_id": "new", "envelope": envelope}))

    def test_unknown_queued_and_sending_still_reconcile_original_rpc(self):
        self.admit()
        cases = [(phase, attempt) for phase in (None, "queued", "sending") for attempt in (None, "attempt")]
        for index, (phase, replay_id) in enumerate(cases, 2):
            envelope = {"message_id": "message-" + str(index), "sequence": index, "payload": {
                "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
            attempt = None if replay_id is None else replay_id + str(index)
            previous = None if phase is None else self.receipt(envelope, phase, attempt)
            if attempt is None:
                self.backend.channel.save("original", "outbound", envelope, previous)
            else:
                self.backend.channel.save_replay("original", attempt, envelope, previous)
            recovered = CandidateDockerBackend(**self.backend.config)
            sent = self.receipt(envelope, replay_id=attempt)
            with self.subTest(phase=phase, replay_id=attempt), patch.object(recovered, "_connect") as connect, \
                 patch.object(recovered, "_inspect_container") as inspect, patch.object(recovered, "_rpc", return_value=sent) as rpc:
                self.assertEqual(self.deliver(recovered, envelope, attempt), sent)
                connect.assert_called_once()
                inspect.assert_called_once()
                rpc.assert_called_once()

    def test_cached_sent_does_not_bypass_identity_or_original_submission_checks(self):
        envelope = self.admit()
        self.backend.channel.save("original", "outbound", envelope, self.receipt(envelope))
        self.backend.channel.save_replay("original", "attempt", envelope, self.receipt(envelope, replay_id="attempt"))
        changed = deepcopy(envelope)
        changed["payload"]["code"] = "forbidden"
        for replay_id in (None, "attempt"):
            for value in (changed, {**envelope, "sequence": 3}):
                with self.subTest(replay_id=replay_id), no_native(self.backend), self.assertRaises(ValueError):
                    self.deliver(self.backend, value, replay_id)
        with no_native(self.backend), self.assertRaisesRegex(ValueError, "Unknown original"):
            self.backend.deliver_input("unknown", envelope)
        with no_native(self.backend), self.assertRaisesRegex(ValueError, "Unknown original"):
            self.backend.replay_input("unknown", envelope, replay_id="attempt")

    def test_malformed_cached_receipts_are_rejected_before_native_io(self):
        envelope = self.admit()
        for replay_id in (None, "attempt"):
            if replay_id is None:
                self.backend.channel.save("original", "outbound", envelope)
            else:
                self.backend.channel.save_replay("original", replay_id, envelope)
            valid = self.receipt(envelope, replay_id=replay_id)
            invalids = [None, {**valid, "sequence": True}, {**valid, "message_id": "other"},
                        {**valid, "extra": 1}, {**valid, "phase": "unknown"}, {**valid, "replay_id": "other"}]
            if replay_id is not None:
                invalids.append(self.receipt(envelope))
            for invalid in invalids:
                with self.backend.channel.database() as db:
                    if replay_id is None:
                        db.execute("UPDATE messages SET receipt=? WHERE message_id=?", (encode_json(invalid), envelope["message_id"]))
                    else:
                        db.execute("UPDATE replays SET receipt=? WHERE replay_id=?", (encode_json(invalid), replay_id))
                with self.subTest(replay_id=replay_id, receipt=invalid), no_native(self.backend), self.assertRaisesRegex(ValueError, "Malformed saved"):
                    self.deliver(self.backend, envelope, replay_id)

    def test_boolean_native_receipt_sequence_cannot_populate_cache(self):
        self.admit()
        envelope = self.value["start"]  # True compares equal to 1 without a strict type check.
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container"), \
             patch.object(self.backend, "_rpc", return_value=self.receipt({**envelope, "sequence": True})):
            with self.assertRaisesRegex(ValueError, "Malformed Candidate delivery receipt"):
                self.backend.deliver_input("original", envelope)
        with self.backend.channel.database() as db:
            self.assertIsNone(db.execute("SELECT receipt FROM messages WHERE message_id=?", (envelope["message_id"],)).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
