"""Original callback advance receipts; explicit transport facts, no native IO."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_evaluation_records as fixtures
from optpilot._active_schemas import REFRESHABLE_ADAPTER_ADVANCE_SQL
from optpilot._content_identity import request_digest
from optpilot._evaluation_advances import confirm_callback_advance
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._evaluation_lifecycle import evaluation_close_blockers, record_evaluation_activity_end, seal_evaluation
from optpilot._evaluation_records import close_connection, ingest_poll, read_connection
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict
from optpilot._experiment_store import database, encode, transaction
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot.evaluation_ledger import read_evaluation, record_actor_state


class EvaluationAdvancesTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationRecordsTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.environment = self.f.save_environment("created", mode="create")
        self.f.evaluation = self.f.save_evaluation("callback", self.f.environment)
        self.f.run = self.f.launch("callback-run", self.f.evaluation)
        self.store, self.run = self.f.store, self.f.run
        self.binding = {"provider_id": "provider", "deployment": {"unit": "explicit wire evidence"}}
        self.options = {**self.binding, "coordinator_id": "coordinator"}
        opened, _ = self.f.open(mode="create")
        self.opened = opened
        self.wire(opened)
        self.f.stream()
        self.counter = 0

    def wire(self, journal_id, *, binding=None):
        journal = lookup_request(self.store, journal_id)
        # These are declared transport observations for ledger unit tests.
        # test_callback_adapter_runtime covers actual pipe validation/receipts.
        marker = {"binding": binding or self.binding, "received": {
            "received_at": journal["terminal_at"], "result_digest": request_digest(journal["terminal"])}}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                (encode({**journal["progress"], "adapter_transport": marker}), journal_id))

    def advance(self, *, at=6):
        self.counter += 1
        return accept_request(self.store, channel="adapter", scope_id="", request_id="advance-" + str(self.counter),
            method="advance", params={"connection_id": "connection", "until": {"next_event": True}},
            evaluation_run_id=self.run, environment_version=self.f.environment, connection_id="connection", at=at)["journal_id"]

    def poll(self, *, at=10, messages=(), gap=False, offset=0, ingest=True, system_time=None):
        cursor = "callback:provider:connection:" + str(offset)
        reported = None if system_time is None else {"position": len(messages), "wall_time": at + 0.1,
                                                      "system_time": system_time}
        journal = self.f.poll(list(messages), cursor=cursor, gap=gap, at=at,
            after=read_connection(self.store, "connection")["poll_cursor"], reported=reported)
        self.wire(journal)
        receipt = ingest_poll(self.store, poll_journal_id=journal, coordinator_id="coordinator", received_at=at+1) if ingest else None
        return journal, receipt

    def terminal(self, journal, boundary, *, at=12):
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {**boundary, "system_time": 17}}, at=at)
        self.wire(journal)

    def ready(self, *, messages=(), offset=0):
        journal = self.advance()
        poll, receipt = self.poll(messages=messages, offset=offset)
        self.terminal(journal, receipt["ingestion_boundary"])
        return journal, poll, receipt

    def confirm(self, journal, **changes):
        return confirm_callback_advance(self.store, journal, **{**self.options, "at": 13, **changes})

    def request_blockers(self, journal):
        return [entry for entry in evaluation_close_blockers(self.store, self.run) if entry["path"] == "requests/" + journal]

    def test_empty_poll_confirms_exact_boundary_without_freshening_system_clock(self):
        journal, poll, ingestion = self.ready()
        before = read_connection(self.store, "connection")
        self.assertTrue(self.request_blockers(journal))
        result = self.confirm(journal)
        self.assertEqual(result["poll_journal_id"], poll)
        self.assertEqual(result["boundary"], {**ingestion["ingestion_boundary"], "system_time": 17})
        self.assertFalse(self.request_blockers(journal))
        self.assertEqual(read_connection(self.store, "connection"), before)
        with database(self.store) as db:
            self.assertIsNone(json.loads(db.execute("SELECT boundary_json FROM evaluation_systems WHERE system_id='system'").fetchone()[0])["system_time"])

    def test_refresh_advances_preserves_receipt_selection_and_original_order(self):
        pending = self.advance()
        committed, _, receipt = self.ready()
        self.confirm(committed)
        rejected = self.advance()
        reconcile_request(self.store, rejected, {"outcome": "rejected",
            "error": {"code": "advance_rejected", "message": "Original advance was rejected.", "details": None}},
            at=12)
        unconfirmed_success = self.advance()
        self.terminal(unconfirmed_success, receipt["ingestion_boundary"])
        failed = self.advance()
        reconcile_request(self.store, failed, {"outcome": "failed",
            "error": {"code": "advance_failed", "message": "Original advance failed.", "details": None}}, at=12)

        visited = []

        def lookup(journal):
            visited.append(journal)
            return lookup_request(self.store, journal)

        coordinator = SimpleNamespace(store=self.store, run_id=self.run,
            environment_version=self.f.environment, reconcile_advance=lookup)
        self.assertFalse(InteractionCoordinator.refresh_advances(coordinator))
        self.assertEqual(visited, [pending, rejected, unconfirmed_success, failed])
        query = f"""SELECT journal_id FROM evaluation_requests
            WHERE evaluation_run_id=? AND environment_version=? AND {REFRESHABLE_ADAPTER_ADVANCE_SQL}
            ORDER BY rowid"""
        with database(self.store) as db:
            plan = [row["detail"] for row in db.execute("EXPLAIN QUERY PLAN " + query,
                                                       (self.run, self.f.environment))]
        self.assertTrue(any("evaluation_requests_refreshable_advance" in step for step in plan), plan)

    def test_exact_advance_receipt_accepts_authenticated_partial_clock_boundary(self):
        self.binding = {"provider_id": "provider", "deployment": {
            "format": "optpilot.callback-adapter-host.v1", "environment_version": self.f.environment}}
        self.options = {**self.binding, "coordinator_id": "coordinator"}
        self.wire(self.opened, binding=self.binding)
        with database(self.store) as db, transaction(db):
            description = dict(self.f.description)
            description["extensions"] = {"exact_system_clock": {
                "arguments_schema": {"type": "number"}, "result_schema": {"type": "number"}, "description": "Exact clock"}}
            db.execute("UPDATE evaluation_connections SET resolution_json=?,adapter_description_json=? WHERE connection_id='connection'",
                       (encode(self.binding), encode(description)))
        from optpilot._evaluation_records import register_callback_message_stream

        register_callback_message_stream(self.store, connection_id="connection", sender_id="sender",
                                         coordinator_id="coordinator", at=5)
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="exact-partial",
            method="advance", params={"connection_id": "connection", "until": {
                "from_system_time": 10, "to_system_time": 11}},
            evaluation_run_id=self.run, environment_version=self.f.environment,
            connection_id="connection", at=6)["journal_id"]
        self.wire(journal)
        poll, ingestion = self.poll(at=10, system_time=10.5)
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {
            **ingestion["ingestion_boundary"], "system_time": 10.5}}, at=12)
        self.wire(journal)
        receipt = self.confirm(journal)
        self.assertEqual(receipt["boundary"]["system_time"], 10.5)
        self.assertEqual(receipt["poll_journal_id"], poll)

    def test_exact_advance_receipt_rejects_clock_past_requested_limit(self):
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="exact-overrun",
            method="advance", params={"connection_id": "connection", "until": {
                "from_system_time": 10, "to_system_time": 11}},
            evaluation_run_id=self.run, environment_version=self.f.environment,
            connection_id="connection", at=6)["journal_id"]
        self.wire(journal)
        poll, ingestion = self.poll(at=10, system_time=10.5)
        self.terminal(journal, {**ingestion["ingestion_boundary"], "system_time": 11.5})
        with self.assertRaisesRegex(ValueError, "within its requested bounds"):
            self.confirm(journal)
        self.assertTrue(self.request_blockers(journal))

    def test_replay_preserves_first_poll_after_newer_empty_cut_and_ignores_retry_time(self):
        journal, poll, _ = self.ready()
        original = self.confirm(journal)
        self.poll(at=20)
        self.assertEqual(self.confirm(journal, at=0), original)
        self.assertEqual(original["poll_journal_id"], poll)
        for changes in ({"provider_id": "wrong"}, {"deployment": {}}, {"coordinator_id": "wrong"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.confirm(journal, **changes)
        self.assertEqual(lookup_request(self.store, journal)["progress"]["system_advance"], original)

    def test_advance_with_equal_poll_cuts_retains_the_first_committed_poll(self):
        journal, first, ingestion = self.ready()
        second, repeated = self.poll()
        self.assertNotEqual(first, second)
        self.assertEqual(ingestion["ingestion_boundary"], repeated["ingestion_boundary"])
        self.assertEqual(self.confirm(journal)["poll_journal_id"], first)

    def test_parallel_confirmation_retains_one_original_receipt(self):
        journal, _, _ = self.ready()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.confirm(journal), range(3)))
        self.assertTrue(all(result == results[0] for result in results))

    def test_unknown_and_failed_advance_stay_blocked_even_with_boundary_value(self):
        for outcome in (None, "unconfirmed", "failed"):
            journal = self.advance()
            if outcome:
                reconcile_request(self.store, journal, {"outcome": outcome,
                    "value": fixtures.boundary(0, 8, 17),
                    "error": {"code": "unknown", "message": "Unsettled original effect", "details": None}}, at=9)
            with self.subTest(outcome=outcome), self.assertRaisesRegex(ValueError, "confirmed successful"):
                self.confirm(journal)
            self.assertTrue(self.request_blockers(journal))

    def test_missing_mismatched_or_old_cut_cannot_confirm(self):
        journal = self.advance(at=8)
        _, old = self.poll(at=6)
        self.terminal(journal, old["ingestion_boundary"])
        with self.assertRaisesRegex(ValueError, "original request history"):
            self.confirm(journal)
        other = self.advance(at=8)
        self.terminal(other, fixtures.boundary(0, 9, None))
        with self.assertRaisesRegex(ValueError, "no exact committed"):
            self.confirm(other)
        self.poll(at=9)
        with self.assertRaisesRegex(ValueError, "no exact committed"):
            self.confirm(other)

    def test_result_wire_and_original_open_binding_are_required(self):
        for target in ("advance", "open", "poll"):
            journal, poll, _ = self.ready()
            selected = {"advance": journal, "open": self.opened, "poll": poll}[target]
            original = lookup_request(self.store, selected)["progress"]
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=json_remove(progress_json,'$.adapter_transport.received') WHERE journal_id=?", (selected,))
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "wire receipt"):
                self.confirm(journal)
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(original), selected))

    def test_gapped_prefix_never_becomes_a_complete_receipt(self):
        journal = self.advance()
        _, receipt = self.poll(messages=[fixtures.message(sequence=2)], gap=True, offset=1)
        self.terminal(journal, receipt["ingestion_boundary"])
        with self.assertRaisesRegex(ValueError, "gap"):
            self.confirm(journal)
        self.assertTrue(self.request_blockers(journal))

    def test_confirmation_is_transactional_and_progress_cannot_forge_or_replace_it(self):
        journal, _, _ = self.ready()
        with self.assertRaisesRegex(ValueError, "reserved"):
            save_request_progress(self.store, journal, {"system_advance": {}})
        with patch("optpilot._evaluation_advances.encode", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.confirm(journal)
        self.assertNotIn("system_advance", lookup_request(self.store, journal)["progress"])
        original = self.confirm(journal)
        save_request_progress(self.store, journal, {"checkpoint": 1})
        self.assertEqual(lookup_request(self.store, journal)["progress"]["system_advance"], original)
        changed = deepcopy(original)
        changed["boundary"]["system_time"] = 99
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal, {"system_advance": changed})

    def test_lifecycle_revalidates_receipt_and_keeps_extension_guard(self):
        journal, _, _ = self.ready()
        original = self.confirm(journal)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=json_set(progress_json,'$.system_advance.boundary.system_time',99) WHERE journal_id=?", (journal,))
        self.assertTrue(self.request_blockers(journal))
        with self.assertRaisesRegex(ValueError, "immutable original"):
            self.confirm(journal)
        self.assertEqual(original["boundary"]["system_time"], 17)
        extension = self.f.request("extension", {"connection_id": "connection", "name": "custom", "arguments": None},
            None, connection="connection", at=14)
        self.assertTrue(self.request_blockers(extension))

    def test_confirmation_time_cannot_precede_terminal_and_old_poll_must_be_ingested(self):
        journal, _, _ = self.ready()
        with self.assertRaisesRegex(ValueError, "precede"):
            self.confirm(journal, at=11)
        other = self.advance()
        self.poll(at=20, ingest=False)
        self.terminal(other, fixtures.boundary(0, 21, None), at=22)
        with self.assertRaisesRegex(ValueError, "no exact committed"):
            self.confirm(other, at=23)

    def test_autonomous_system_is_explicitly_outside_callback_confirmation(self):
        journal, _, _ = self.ready()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET session_json=json_set(session_json,'$.clock_mode','autonomous') WHERE connection_id='connection'")
        with self.assertRaisesRegex(ValueError, "requires an external system"):
            self.confirm(journal)
        self.assertTrue(self.request_blockers(journal))

    def test_confirmed_advance_allows_separate_activity_end_and_seal_after_cleanup(self):
        journal, _, _ = self.ready()
        self.confirm(journal)
        procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        execution = prepare_execution(self.store, submission_id="procedure",
            backend_binding={"adapter": self.f.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "backend", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}}, input=None,
            prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "evaluation_run", "id": self.run}, {"kind": "program_run", "id": procedure}], at=14)
        update_execution(self.store, execution["execution_id"], state={"status": "succeeded", "uncertainty": False, "native": {}},
            result={"status": "available", "value": None, "usage": [], "issues": []}, at=15)
        record_actor_state(self.store, procedure, {"status": "succeeded", "uncertainty": False,
            "execution_ids": [execution["execution_id"]], "candidates": None}, at=15)
        close = self.f.request("close", {"connection_id": "connection", "action": "terminate"},
            {"disconnected": True, "terminated": True}, connection="connection", at=16)
        close_connection(self.store, close_journal_id=close, coordinator_id="coordinator", at=17)
        self.assertEqual(evaluation_close_blockers(self.store, self.run), [])
        self.assertEqual(record_evaluation_activity_end(self.store, self.run, at=18)["activity_ended_at"], 18)
        self.assertEqual(seal_evaluation(self.store, self.run, at=19)["sealed_at"], 19)
        self.assertEqual(self.confirm(journal, at=0)["confirmed_at"], 13)


if __name__ == "__main__":
    unittest.main()
