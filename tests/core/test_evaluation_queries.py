"""Bounded author inspection; these tests do not assert runtime authorization."""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from optpilot._content_identity import BlobRef, canonical_json_bytes
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, transaction
from optpilot.definition_resources import store_file
from optpilot.evaluation_queries import (
    evaluation_page, issue_page, read_evidence, record_page, request_page,
)


class EvaluationQueriesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        # Query fixtures deliberately exercise persisted SQL shape. Author-side
        # definition validity and runtime protocol admission have separate tests.
        with database(self.store) as db, transaction(db):
            db.execute("INSERT INTO versions(id,artifact,revision,spec) VALUES ('fixed','fixture',1,'{}')")
            self.blob = put_json(db, {"value": None})
            for suffix in ("a", "b"):
                self._run(db, "evaluation-" + suffix)
                db.execute(
                    """INSERT INTO evaluation_systems
                       (system_id,coordinator_id,clock_mode,boundary_json,first_seen_at)
                       VALUES (?,?,'external','{"position":0,"wall_time":1,"system_time":0}',1)""",
                    ("system-" + suffix, "coordinator-" + suffix),
                )
                self._request(db, "open-" + suffix, "evaluation-" + suffix)
                db.execute(
                    """INSERT INTO evaluation_connections
                       (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,
                        initial_blob,events_json,adapter_description_json,resolution_json,session_json,opened_at)
                       VALUES (?,?,'fixed',?,?,?,'[]','{}','{}','{}',1)""",
                    ("connection-" + suffix, "evaluation-" + suffix, "system-" + suffix,
                     "open-" + suffix, self.blob),
                )
                db.execute(
                    """INSERT INTO evaluation_message_streams
                       (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                       VALUES (?,'fixed',?,?,1)""",
                    ("sender-" + suffix, "system-" + suffix, "connection-" + suffix),
                )

    def _run(self, db, identity):
        db.execute(
            """INSERT INTO evaluation_runs
               (id,evaluation_version,runtime_json,resolution_json,allocated_at)
               VALUES (?,'fixed','{}','{}',1)""", (identity,),
        )

    def _request(self, db, identity, evaluation="evaluation-a"):
        db.execute(
            """INSERT INTO evaluation_requests
               (journal_id,channel,scope_id,request_id,evaluation_run_id,method,params_blob,content_digest,accepted_at)
               VALUES (?,'adapter','',?,?,'poll',?,'digest',1)""",
            (identity, identity, evaluation, self.blob),
        )

    def _seed(self, kind, count, *, offset=0):
        with database(self.store) as db, transaction(db):
            for number in range(offset + 1, offset + count + 1):
                identity = f"{kind}-{number:04d}"
                if kind == "evaluations":
                    self._run(db, identity)
                elif kind == "requests":
                    self._request(db, identity)
                elif kind == "records":
                    db.execute(
                        """INSERT INTO evaluation_message_records
                           (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                           VALUES (?,'system-a',?,1,?,'sender-a',?,?,'event')""",
                        (identity, number, "message-" + identity, number, self.blob),
                    )
                else:
                    db.execute(
                        """INSERT INTO evaluation_evidence_issues
                           (issue_id,system_id,evaluation_run_id,kind,evidence_blob,recorded_at)
                           VALUES (?,'system-a','evaluation-a','event_gap',?,1)""", (identity, self.blob),
                    )

    def _page(self, kind, **kwargs):
        if kind == "evaluations":
            return evaluation_page(self.store, **kwargs)
        if kind == "requests":
            return request_page(self.store, "evaluation-a", **kwargs)
        if kind == "records":
            return record_page(self.store, "system-a", **kwargs)
        return issue_page(self.store, evaluation_run_id="evaluation-a", **kwargs)

    def _edit_cursor(self, cursor, **changes):
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        value.update(changes)
        return base64.urlsafe_b64encode(canonical_json_bytes(value)).decode().rstrip("=")

    def test_many_rows_are_bounded_descending_and_complete(self):
        identities = {"evaluations": "id", "requests": "journal_id", "records": "record_id", "issues": "issue_id"}
        for kind, key in identities.items():
            with self.subTest(kind=kind):
                self._seed(kind, 625)
                first = self._page(kind, limit=500)
                self.assertEqual(len(first[kind]), 500)
                self.assertTrue(first["has_more"])
                second = self._page(kind, limit=500, cursor=first["next_cursor"])
                self.assertFalse(second["has_more"])
                self.assertIsNone(second["next_cursor"])
                found = [item[key] for item in first[kind] + second[kind]]
                expected = [f"{kind}-{number:04d}" for number in range(625, 0, -1)]
                if kind == "evaluations":
                    expected += ["evaluation-b", "evaluation-a"]
                elif kind == "requests":
                    expected += ["open-a"]
                self.assertEqual(found, expected)
                self.assertEqual(len(found), len(set(found)))

    def test_concurrent_insert_does_not_change_existing_page_membership(self):
        for kind in ("evaluations", "requests", "records", "issues"):
            with self.subTest(kind=kind):
                self._seed(kind, 8)
                first = self._page(kind, limit=3)
                # A different connection commits new membership between reads.
                self._seed(kind, 1, offset=8)
                found = list(first[kind])
                cursor = first["next_cursor"]
                while cursor:
                    page = self._page(kind, limit=3, cursor=cursor)
                    found.extend(page[kind])
                    cursor = page["next_cursor"]
                self.assertNotIn(f"{kind}-0009", json.dumps(found))
                self.assertIn(f"{kind}-0009", json.dumps(self._page(kind, limit=1)[kind]))

    def test_issue_owner_is_explicit_and_shared_issue_is_not_duplicated(self):
        self._seed("issues", 1)
        by_evaluation = issue_page(self.store, evaluation_run_id="evaluation-a")
        by_system = issue_page(self.store, system_id="system-a")
        self.assertEqual(by_evaluation["issues"], by_system["issues"])
        self.assertEqual(issue_page(self.store, system_id="system-b")["issues"], [])
        for options in ({}, {"evaluation_run_id": "evaluation-a", "system_id": "system-a"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "exactly one"):
                issue_page(self.store, **options)

    def test_default_limits_unknown_owners_and_invalid_limits(self):
        self.assertEqual(evaluation_page(self.store)["limit"], 50)
        self.assertEqual(request_page(self.store, "evaluation-a")["limit"], 50)
        self.assertEqual(record_page(self.store, "system-a")["limit"], 100)
        for unknown in ("missing", "", False):
            for call in (
                lambda: request_page(self.store, unknown),
                lambda: record_page(self.store, unknown),
                lambda: issue_page(self.store, evaluation_run_id=unknown),
                lambda: issue_page(self.store, system_id=unknown),
            ):
                with self.subTest(owner=unknown), self.assertRaises(ValueError):
                    call()
        for kind in ("evaluations", "requests", "records", "issues"):
            for limit in (True, False, None, 0, -1, 501, 1.0, "2"):
                with self.subTest(kind=kind, limit=limit), self.assertRaises(ValueError):
                    self._page(kind, limit=limit)

    def test_cursor_rejects_malformed_future_and_invalid_boundaries(self):
        self._seed("evaluations", 5)
        cursor = evaluation_page(self.store, limit=2)["next_cursor"]
        malformed = [False, 3, "", "!", "x" * 4097,
                     base64.urlsafe_b64encode(b"[]").decode()]
        malformed += [self._edit_cursor(cursor, **change) for change in (
            {"v": True}, {"v": 2}, {"extra": "field"}, {"watermark": True}, {"watermark": 0},
            {"watermark": 2**63}, {"watermark": 1000}, {"last": True}, {"last": 0},
            {"last": -1}, {"last": 1000}, {"last": [1]},
        )]
        for invalid in malformed:
            with self.subTest(cursor=invalid), self.assertRaisesRegex(ValueError, "Invalid cursor"):
                evaluation_page(self.store, cursor=invalid)
        decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        duplicate = base64.urlsafe_b64encode((decoded[:-1] + ',"v":1}').encode()).decode()
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            evaluation_page(self.store, cursor=duplicate)

    def test_cursor_is_scoped_to_store_query_and_owner_and_existing_rows(self):
        self._seed("requests", 5)
        self._seed("issues", 5)
        cursor = request_page(self.store, "evaluation-a", limit=2)["next_cursor"]
        for call in (
            lambda: request_page(self.store, "evaluation-b", cursor=cursor),
            lambda: evaluation_page(self.store, cursor=cursor),
            lambda: issue_page(self.store, evaluation_run_id="evaluation-a", cursor=cursor),
            lambda: request_page(self.root / "another-store", "evaluation-a", cursor=cursor),
        ):
            with self.assertRaisesRegex(ValueError, "Invalid cursor"):
                call()
        self.assertEqual(request_page(self.store / ".", "evaluation-a", cursor=cursor),
                         request_page(self.store, "evaluation-a", cursor=cursor))
        with database(self.store) as db:
            other_owner = db.execute("SELECT rowid FROM evaluation_requests WHERE journal_id='open-b'").fetchone()[0]
        for field in ("last", "watermark"):
            changes = {field: other_owner}
            if field == "watermark":
                changes["last"] = 1
            with self.assertRaisesRegex(ValueError, "Invalid cursor"):
                request_page(self.store, "evaluation-a", cursor=self._edit_cursor(cursor, **changes))
        with database(self.store) as db, transaction(db):
            db.execute("DELETE FROM evaluation_requests WHERE journal_id='requests-0001'")
            missing = other_owner + 1
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            request_page(self.store, "evaluation-a", cursor=self._edit_cursor(cursor, last=missing))
        issue_cursor = issue_page(self.store, evaluation_run_id="evaluation-a", limit=2)["next_cursor"]
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            issue_page(self.store, system_id="system-a", cursor=issue_cursor)

    def test_pages_do_not_select_json_payloads_or_blobs(self):
        huge = canonical_json_bytes({"private": "x" * 1_000_000}).decode()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET runtime_json=?,resolution_json=?", (huge, huge))
            db.execute("UPDATE evaluation_requests SET progress_json=?,unconfirmed_json=?", (huge, huge))
        self._seed("records", 1)
        self._seed("issues", 1)
        forbidden = {
            "runtime_json", "resolution_json", "issues_json", "progress_json", "unconfirmed_json",
            "terminal_json", "spec", "bytes", "options_json", "state_json",
        }

        @contextmanager
        def guarded(store):
            with database(store) as db:
                def authorize(action, table, column, *_):
                    if action == sqlite3.SQLITE_READ and column in forbidden:
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                db.set_authorizer(authorize)
                yield db

        with patch("optpilot.evaluation_queries.database", guarded):
            for kind in ("evaluations", "requests", "records", "issues"):
                self.assertLess(len(json.dumps(self._page(kind))), 10000)

    def test_large_metadata_is_explicitly_unavailable_not_truncated_identity(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET method=? WHERE journal_id='open-a'", ("汉" * 2000,))
        item, = request_page(self.store, "evaluation-a")["requests"]
        self.assertIsNone(item["method"])
        self.assertEqual(item["metadata_unavailable"], ["method"])

    def test_evidence_returns_verified_json_at_exact_byte_limit(self):
        for value in (None, {"nested": [False, "中文", 0]}):
            with database(self.store) as db, transaction(db):
                ref = put_json(db, value)
            size = len(canonical_json_bytes(value))
            self.assertEqual(read_evidence(self.store, ref, max_bytes=size),
                             {"ref": ref, "size": size, "verified": True, "value": value})

    def test_oversized_evidence_does_not_read_hash_or_parse_payload(self):
        payload = canonical_json_bytes({"private": "x" * 1_000_000})
        with database(self.store) as db, transaction(db):
            ref = store_file(db, payload)["ref"]
        traced = []

        @contextmanager
        def guarded(store):
            with database(store) as db:
                db.set_trace_callback(traced.append)
                def bounded_row(cursor, row):
                    self.assertFalse(any(isinstance(value, bytes) and len(value) > 65536 for value in row))
                    return sqlite3.Row(cursor, row)
                db.row_factory = bounded_row
                yield db

        with patch("optpilot.evaluation_queries.database", guarded), \
                patch("optpilot.evaluation_queries._verify_bytes") as verify, \
                patch("optpilot.evaluation_queries.json_copy") as parse:
            result = read_evidence(self.store, ref)
            verify.assert_not_called()
            parse.assert_not_called()
        self.assertEqual(result, {"ref": ref, "size": len(payload), "verified": False, "unavailable": "too-large"})
        blob_reads = [statement for statement in traced if "FROM blobs" in statement]
        self.assertEqual(len(blob_reads), 1)
        self.assertIn("CASE WHEN", blob_reads[0])
        self.assertIn("length(bytes)<=65536", blob_reads[0])

    def test_evidence_rejects_tampering_invalid_json_and_noncanonical_content(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"null", self.blob))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            read_evidence(self.store, self.blob)
        for payload in (b"not JSON", b'{"x": NaN}', b'{"x":1,"x":2}', b'{ "x": 1 }', b'"\xff"'):
            with self.subTest(payload=payload):
                with database(self.store) as db, transaction(db):
                    ref = store_file(db, payload)["ref"]
                with self.assertRaisesRegex(ValueError, "Invalid JSON evidence"):
                    read_evidence(self.store, ref)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes='text corruption' WHERE id=?", (self.blob,))
        with self.assertRaisesRegex(ValueError, "not bytes"):
            read_evidence(self.store, self.blob)

    def test_evidence_rejects_wrong_reference_class_unknown_refs_and_invalid_budgets(self):
        for ref in ("directory:sha256:" + "a" * 64, {"class": "File", "ref": self.blob},
                    {"class": "Directory", "ref": self.blob}, "alias", None, False):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                read_evidence(self.store, ref)
        with self.assertRaisesRegex(ValueError, "Unknown evidence blob"):
            read_evidence(self.store, str(BlobRef.from_bytes(b"unknown")))
        for maximum in (True, False, None, 0, -1, 262145, 2.5, "100"):
            with self.subTest(max_bytes=maximum), self.assertRaises(ValueError):
                read_evidence(self.store, self.blob, max_bytes=maximum)


if __name__ == "__main__":
    unittest.main()
