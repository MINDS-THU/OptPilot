"""Private replay queue contracts; these spool tests do not claim isolation."""

from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import optpilot
from optpilot.sdk import candidate_protocol


class CandidateReplaySpoolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(optpilot.__file__).parent / "_candidate_guardian.py"
        spec = importlib.util.spec_from_file_location("candidate_guardian_test", path)
        self.guardian = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"candidate_protocol": candidate_protocol}), patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(self.guardian)
        self.guardian.CONTROL = Path(temporary.name)
        self.start = {"message_id": "start", "sequence": 1, "payload": {
            "type": "program_started", "program_run_id": "actor", "role": "candidate", "options": None}}
        self.config = {"start": self.start, "max_line_bytes": 4096, "max_messages": 10, "max_journal_bytes": 65536}
        self.spool = self.guardian.Spool(self.config)

    def rows(self):
        with self.spool.database() as db:
            return [dict(row) for row in db.execute("SELECT * FROM deliveries ORDER BY rowid")]

    def test_original_receipt_does_not_confirm_new_replay_attempt(self):
        with self.spool.database() as db:
            db.execute("UPDATE deliveries SET phase='sent',offset=100")
        self.assertEqual(self.spool.put("outbound", self.start)["phase"], "sent")
        receipt = self.spool.replay("resume-a", self.start)
        self.assertEqual(receipt, {"replay_id": "resume-a", "message_id": "start", "sequence": 1, "phase": "queued"})
        self.assertEqual([row["phase"] for row in self.rows()], ["sent", "queued"])
        self.assertEqual(self.spool.replay("resume-a", self.start), receipt)
        with self.spool.database() as db:
            db.execute("UPDATE deliveries SET phase='sent',offset=100 WHERE replay_id='resume-a'")
        self.assertEqual(self.spool.replay("resume-a", self.start)["phase"], "sent")
        self.assertEqual(self.spool.replay("resume-b", self.start)["phase"], "queued")
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.spool.put("outbound", self.start)["phase"], "sent")
        self.assertEqual(len(self.rows()), 3)

    def test_replay_of_unseen_original_creates_one_delivery_and_conflicts_roll_back(self):
        envelope = {"message_id": "error", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        self.spool.replay("attempt", envelope)
        self.assertEqual(len(self.rows()), 2)  # startup plus exactly one explicit replay
        self.spool.put("outbound", envelope)
        self.assertEqual(len(self.rows()), 2)
        changed = deepcopy(envelope)
        changed["payload"]["code"] = "forbidden"
        with self.assertRaisesRegex(ValueError, "identity conflict"):
            self.spool.replay("attempt", changed)
        other = {**envelope, "message_id": "other", "sequence": 3}
        with self.assertRaisesRegex(ValueError, "Replay identity conflict"):
            self.spool.replay("attempt", other)
        with self.spool.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)

    def test_interrupted_partial_write_is_not_queued_again_on_attempt_retry(self):
        self.spool.replay("attempt", self.start)
        with self.spool.database() as db:
            db.execute("UPDATE deliveries SET phase='sending',offset=17 WHERE replay_id='attempt'")
        receipt = self.spool.replay("attempt", self.start)
        self.assertEqual(receipt["phase"], "sending")
        self.assertEqual((len(self.rows()), self.rows()[1]["offset"]), (2, 17))
        self.spool.state(ended_at=1)
        self.assertEqual(self.spool.replay("attempt", self.start), receipt)
        with self.assertRaisesRegex(ValueError, "already ended"):
            self.spool.replay("new-attempt", self.start)

    def test_replay_entries_are_bounded_but_exact_retry_does_not_consume_capacity(self):
        self.config["max_messages"] = 3
        self.spool.replay("one", self.start)
        self.spool.replay("two", self.start)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.spool.replay("three", self.start)
        self.spool.replay("one", self.start)
        self.assertEqual(len(self.rows()), 3)
        self.config["max_messages"] = 100
        self.config["max_journal_bytes"] = 3 * len(candidate_protocol.encode_json(self.start))
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.spool.replay("three", self.start)
        for invalid in (None, True, "", "x" * 513):
            with self.assertRaises(ValueError):
                self.spool.replay(invalid, self.start)

    def test_usage_counts_confirmed_messages_and_replays_together(self):
        inbound = {"message_id": "复核", "sequence": 1, "payload": {"type": "resume", "after_sequence": 0}}
        encode = candidate_protocol.encode_json
        exact_size = 2 * len(encode(self.start)) + len(encode(inbound))
        self.config["max_journal_bytes"] = exact_size
        self.spool.put("inbound", inbound)
        self.spool.replay("first", self.start)
        self.spool.put("inbound", inbound)
        self.spool.replay("first", self.start)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.spool.replay("second", self.start)
        with self.spool.database() as db:
            self.assertEqual(tuple(db.execute("SELECT frame_count,frame_bytes FROM channel_usage").fetchone()), (3, exact_size))


if __name__ == "__main__":
    unittest.main()
