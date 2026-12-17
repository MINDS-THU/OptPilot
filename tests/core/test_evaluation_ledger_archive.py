"""Verify the standalone ledger through the supported transfer and query path."""

import hashlib
import os
import sqlite3
import stat
import unittest
from unittest.mock import patch

import test_evaluation_ledger_archive_source as source_fixture

from optpilot import evaluation_ledger_archive as archive
from optpilot._content_identity import request_digest
from optpilot._database_migrations import DatabaseSchemaError
from optpilot._experiment_store import database, encode
from optpilot.evaluation_queries import evaluation_report


class EvaluationLedgerArchiveTests(unittest.TestCase):
    def setUp(self):
        fixture = source_fixture.EvaluationLedgerArchiveSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store, self.version, self.root = fixture.store, fixture.version, fixture.fixture.root
        self.source = self.store / "experiments.sqlite3"
        self.exported = self.root / "archive.sqlite3"
        self.destination = self.root / "restored.sqlite3"
        rows = [{"value": 9007199254740993}]
        fixture.edit("UPDATE evaluation_reports SET rows_digest=?,result_json=?",
                     (request_digest(rows), encode({"rows": rows})))

    def export(self):
        return archive.export(self.store, self.version, "a", self.exported, include_private=True)

    def test_move_restore_and_query_without_original_ledger(self):
        expected = evaluation_report(self.store, self.version, "a", revision=2)
        before = self.source.read_bytes()
        preview = archive.preview(self.store, self.version, "a")
        self.assertEqual(preview["tables"]["evaluation_reports"], 2)
        self.assertTrue(preview["requires_private_opt_in"])
        metadata = self.export()
        self.assertEqual(before, self.source.read_bytes())
        payload = self.exported.read_bytes()
        sha256 = hashlib.sha256(payload).hexdigest()
        self.assertEqual(metadata["sha256"], sha256)
        self.store.rename(self.root / "removed-source")
        archive.restore(self.exported, self.destination, sha256=sha256)
        self.exported.unlink()
        self.assertEqual(self.destination.read_bytes(), payload)
        self.assertEqual(archive.report(self.destination, sha256=sha256, revision=2), expected)
        with archive.open_read_only(self.destination, sha256=sha256) as (db, opened):
            self.assertEqual(opened["evaluation_run_id"], "a")
            self.assertEqual(db.execute("SELECT id FROM evaluation_runs").fetchone()[0], "a")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM evaluation_reports")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode) & 0o077, 0)

    def test_rejects_modified_file_before_sqlite_opens_and_never_replaces(self):
        with self.assertRaisesRegex(ValueError, "include-private"):
            archive.export(self.store, self.version, "a", self.exported)
        sha256 = self.export()["sha256"]
        with self.assertRaises(FileExistsError):
            self.export()
        with self.exported.open("ab") as stream:
            stream.write(b"changed")
        with patch("optpilot.evaluation_ledger_archive.sqlite3.connect", side_effect=AssertionError("opened")):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                archive.restore(self.exported, self.destination, sha256=sha256)
        self.assertFalse(self.destination.exists())

    def test_live_store_cannot_open_an_archive_as_writable(self):
        sha256 = self.export()["sha256"]
        folder = self.root / "recovery"
        folder.mkdir()
        target = folder / "experiments.sqlite3"
        archive.restore(self.exported, target, sha256=sha256)
        with self.assertRaisesRegex(DatabaseSchemaError, "isolated Evaluation archive"):
            with database(folder):
                self.fail("An archive opened through the live writer.")
        self.assertEqual(list(folder.iterdir()), [target])
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), sha256)
