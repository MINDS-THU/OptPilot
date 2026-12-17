"""Private acknowledgements use committed poll provenance and original cuts."""

import unittest

import test_evaluation_records as records_fixture
from optpilot._batch_coordinator import committed_batch_receipt
from optpilot._content_identity import request_digest
from optpilot._evaluation_records import ingest_poll, read_connection
from optpilot._evaluation_requests import lookup_request
from optpilot._experiment_store import database, encode, transaction


class BatchCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = records_fixture.EvaluationRecordsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.fixture.open()
        self.fixture.stream("sender")
        self.fixture.stream("core")
        self.deployment = {"test": "explicit wire fixture"}
        self.options = {"provider_id": "provider", "deployment": self.deployment, "coordinator_id": "coordinator"}

    def cursor(self, n):
        return "batch:provider:connection:" + str(n)

    def poll(self, messages, offset, *, at=10, ingest=True, gap=False):
        journal = self.fixture.poll(messages, after=read_connection(self.store, "connection")["poll_cursor"],
                                    cursor=self.cursor(offset), gap=gap, at=at)
        request = lookup_request(self.store, journal)
        # Unit fixture only; AdapterRuntime tests exercise actual pipe validation.
        marker = {"binding": {"provider_id": "provider", "deployment": self.deployment},
                  "received": {"result_digest": request_digest(request["terminal"])}}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode({"adapter_transport": marker}), journal))
        if ingest:
            ingest_poll(self.store, poll_journal_id=journal, coordinator_id="coordinator", received_at=at + 1)
        return journal

    def receipt(self, journal):
        return committed_batch_receipt(self.store, journal, **self.options)

    def test_not_ingested_is_not_acknowledged(self):
        journal = self.poll([], 0, ingest=False)
        with self.assertRaisesRegex(ValueError, "not committed"):
            self.receipt(journal)

    def test_new_empty_poll_confirms_new_cut_same_cursor_and_old_replay_is_frozen(self):
        first = self.poll([], 0)
        original = self.receipt(first)
        second = self.poll([], 0, at=12)
        newer = self.receipt(second)
        self.assertNotEqual(original["receipt_id"], newer["receipt_id"])
        self.assertEqual(original["cursor"], newer["cursor"])
        self.assertEqual(original["boundary"]["position"], newer["boundary"]["position"])
        self.assertLess(original["boundary"]["wall_time"], newer["boundary"]["wall_time"])
        self.assertEqual(original, self.receipt(first))

    def test_outbox_offset_is_distinct_from_committed_core_position(self):
        local = records_fixture.message(sender="core", payload={"type": "call", "call_id": "local-call",
                                                                "operation": "work", "arguments": 1})
        self.fixture.append_local(local, at=8)
        journal = self.poll([records_fixture.message()], 1)
        receipt = self.receipt(journal)
        self.assertEqual(receipt["cursor"], self.cursor(1))
        self.assertEqual(receipt["messages"][0]["position"], 2)

    def test_multiple_polls_reconstruct_full_prefix_from_their_saved_records(self):
        first = self.poll([records_fixture.message()], 1)
        frozen = self.receipt(first)
        second = self.poll([records_fixture.message(sequence=2)], 2, at=12)
        result = self.receipt(second)
        self.assertEqual([item["sequence"] for item in result["messages"]], [1, 2])
        self.assertEqual(result["messages"][0], frozen["messages"][0])
        self.assertEqual(self.receipt(first), frozen)

    def test_provider_echo_retains_original_local_position(self):
        local = records_fixture.message(sender="core", payload={"type": "call", "call_id": "local-call",
                                                                "operation": "work", "arguments": 1})
        self.fixture.append_local(local, at=8)
        journal = self.poll([local, records_fixture.message()], 2)
        self.assertEqual([item["position"] for item in self.receipt(journal)["messages"]], [1, 2])

    def test_wire_receipt_must_match_actual_terminal_return(self):
        journal = self.poll([], 0)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=json_remove(progress_json,'$.adapter_transport.received') WHERE journal_id=?",
                       (journal,))
        with self.assertRaisesRegex(ValueError, "wire receipt"):
            self.receipt(journal)

    def test_reported_cursor_cannot_acknowledge_unobserved_prefix(self):
        journal = self.poll([], 2)
        with self.assertRaisesRegex(ValueError, "exact ingested outbox slice"):
            self.receipt(journal)

    def test_gap_is_retained_as_evidence_not_acknowledged_as_complete_prefix(self):
        journal = self.poll([records_fixture.message(sequence=2)], 1, gap=True)
        with self.assertRaisesRegex(ValueError, "recorded gap"):
            self.receipt(journal)


if __name__ == "__main__":
    unittest.main()
