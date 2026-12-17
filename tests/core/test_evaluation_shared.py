"""Shared author query ownership, exact numbers, bounded pages and no writes."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import evaluation_shared as shared
from optpilot._experiment_store import database, transaction
from evaluation_shared_fixture import seed_shared_fixture


class SharedQueryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="optpilot-shared-query-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "ledger"
        self.fixture = seed_shared_fixture(self.store, self.root / "source")

    def page(self, kind="connection", **changes):
        options = {"kind": kind, **({"connection_id": self.fixture["connection"]} if kind != "connection" else {}), **changes}
        return shared.evaluation_shared_page(self.store, self.fixture["evaluation_version"], self.fixture["run"], **options)

    def edit(self, sql, parameters=()):
        with database(self.store) as db, transaction(db):
            db.execute(sql, parameters)

    def fingerprints(self):
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.store.glob("experiments.sqlite3*") if not path.name.endswith("-shm")}

    def test_connection_scope_shared_count_and_original_boundary(self):
        value, = self.page()["page"]["items"]
        self.assertEqual(value["id"], self.fixture["connection"])
        self.assertEqual(value["connection_count"], 3)
        self.assertEqual(value["boundary_json"], self.fixture["boundary_json"])
        self.assertIsNone(value["termination_confirmed_at"])

    def test_visible_streams_include_same_environment_peer_exclude_other_environment(self):
        items, cursor = [], None
        while True:
            page = self.page("record", limit=3, cursor=cursor)["page"]
            items.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(len(items), self.fixture["visible_record_count"])
        self.assertEqual({item["sender_id"] for item in items}, {"owner-sender", "peer-sender"})
        self.assertNotIn(self.fixture["foreign_record"], [item["id"] for item in items])
        self.assertEqual(items[-1]["position"], "9007199254740000")

    def test_controls_and_operations_are_local_to_run_and_keep_pending_separate(self):
        control, = self.page("control")["page"]["items"]
        self.assertEqual(control["id"], "control-shared-run")
        self.assertFalse(control["active"])
        self.assertEqual(control["revision"], "2")
        self.assertEqual(control["confirmed_boundary_json"], self.fixture["boundary_json"])
        operations = {item["id"]: item for item in self.page("operation")["page"]["items"]}
        self.assertEqual(set(operations), {"advance-owner", "control-owner", "pending-close-owner"})
        self.assertIsNone(operations["pending-close-owner"]["outcome"])
        self.assertEqual(operations["advance-owner"]["boundary_json"], self.fixture["boundary_json"])
        self.assertEqual(operations["advance-owner"]["recorded_confirmation"], "system_advance")
        self.assertEqual(operations["control-owner"]["recorded_confirmation"], "control_change")

    def test_cross_run_version_connection_and_cursor_scope_are_rejected(self):
        for connection in (self.fixture["peer_connection"], self.fixture["foreign_connection"], "missing"):
            with self.subTest(connection=connection), self.assertRaises(ValueError):
                self.page("record", connection_id=connection)
        with self.assertRaises(ValueError):
            shared.evaluation_shared_page(self.store, self.fixture["other_version"], self.fixture["run"], kind="connection")
        cursor = self.page("record", limit=1)["page"]["next_cursor"]
        for changes in ({"kind": "control"}, {"connection_id": self.fixture["peer_connection"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.page(cursor=cursor, **{"kind": "record", **changes})
        clone = self.root / "clone"
        clone.mkdir()
        (clone / "experiments.sqlite3").write_bytes((self.store / "experiments.sqlite3").read_bytes())
        with self.assertRaises(ValueError):
            shared.evaluation_shared_page(clone, self.fixture["evaluation_version"], self.fixture["run"],
                kind="record", connection_id=self.fixture["connection"], cursor=cursor)

    def test_cursor_freezes_insertion_membership_and_rejects_deleted_boundary(self):
        first = self.page("record", limit=1)["page"]
        self.edit("""INSERT INTO evaluation_message_records(record_id,system_id,position,wall_time,message_id,sender_id,
            sequence,envelope_blob,payload_type) SELECT 'new',system_id,9007199254740993,11,'new','owner-sender',99,
            envelope_blob,'event' FROM evaluation_message_records LIMIT 1""")
        rest, cursor = [], first["next_cursor"]
        while cursor:
            page = self.page("record", cursor=cursor)["page"]
            rest.extend(page["items"])
            cursor = page["next_cursor"]
        self.assertNotIn("new", [item["id"] for item in rest])
        self.assertEqual(self.page("record", limit=1)["page"]["items"][0]["id"], "new")
        self.edit("DELETE FROM evaluation_message_records WHERE record_id=?", (first["items"][0]["id"],))
        with self.assertRaises(ValueError):
            self.page("record", cursor=first["next_cursor"])

    def test_all_queries_leave_database_bytes_unchanged_and_expose_no_private_fields(self):
        # Establish the WAL sidecars before hashing; a first mode=ro connection
        # may create an empty WAL/SHM even though no database row is written.
        with database(self.store) as keeper:
            keeper.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()
            before = self.fingerprints()
            result = [self.page(kind) for kind in ("connection", "record", "control", "operation")]
            self.assertEqual(before, self.fingerprints())
        text = json.dumps(result)
        for forbidden in ("DO_NOT_EXPOSE", "private", "credentials", "envelope_blob", "params_blob", "control_blob", "resolution_json"):
            self.assertNotIn(forbidden, text)

    def test_empty_run_is_not_query_failure(self):
        result = shared.evaluation_shared_page(self.store, self.fixture["evaluation_version"], self.fixture["empty_run"], kind="connection")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["page"]["items"], [])

    def test_oversized_metadata_and_sql_budget_return_explicit_unavailable(self):
        self.edit("UPDATE evaluation_message_records SET message_id=? WHERE record_id='record-000'", ("大" * 2000,))
        self.assertEqual(self.page("record")["status"], "available")
        self.assertEqual(self.page("record", cursor=self.page("record")["page"]["next_cursor"])["status"], "query_too_large")
        self.edit("UPDATE evaluation_systems SET boundary_json=?", (json.dumps({"position": 0, "wall_time": 1, "system_time": "x" * 5000}),))
        self.assertEqual(self.page()["status"], "query_too_large")
        with patch.object(shared, "_SQL_STEPS", 0):
            self.assertEqual(self.page()["status"], "query_too_large")

    def test_invalid_arguments_do_not_create_a_store(self):
        for changes in ({"limit": True}, {"limit": 11}, {"limit": 0}, {"kind": "bad"},
                        {"connection_id": "owner-connection"}, {"cursor": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.page(**changes)
        missing = self.root / "missing"
        with self.assertRaises(FileNotFoundError):
            shared.evaluation_shared_page(missing, self.fixture["evaluation_version"], self.fixture["run"], kind="connection")
        self.assertFalse(missing.exists())

    def test_corrupt_boundary_and_nonterminal_outcome_are_rejected(self):
        self.edit("UPDATE evaluation_requests SET terminal_json='{" + '"outcome":"unconfirmed","value":null' + "}' WHERE journal_id='advance-owner'")
        with self.assertRaises(ValueError):
            self.page("operation")
        original = json.loads(self.fixture["boundary_json"])
        for change in ({"position": True}, {"wall_time": "time"}, {"extra": 1}):
            value = {**deepcopy(original), **change}
            self.edit("UPDATE evaluation_systems SET boundary_json=?", (json.dumps(value),))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.page()

    def test_connection_environment_must_belong_to_fixed_evaluation(self):
        self.edit("UPDATE evaluation_connections SET environment_version=? WHERE connection_id=?",
                  (self.fixture["foreign_environment"], self.fixture["connection"]))
        with self.assertRaises(ValueError):
            self.page()


if __name__ == "__main__":
    unittest.main()
