"""Migration 8 extends the published ledger without rewriting migrations 1–7."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from optpilot._active_schemas import EVALUATION_INTERACTION_SQL, EXPERIMENT_SCHEMA
from optpilot import _database_migrations
from optpilot._database_migrations import open_database, validate_schema
from test_active_database_migrations import snapshot
from test_definition_ledger_contract import PUBLISHED_MIGRATIONS


V7 = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:7])
V8 = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:8])
V9 = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:9])
V10 = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:10])
V11 = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:11])
ADDED = {"evaluation_system_requests", "evaluation_reply_handles", "evaluation_program_messages"}


class EvaluationInteractionMigrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "ledger.sqlite3"

    def baseline(self):
        with closing(open_database(self.path, V7)) as db, db:
            db.execute("INSERT INTO blobs VALUES ('retained',?)", (b'fixed bytes\x00',))
            db.execute("CREATE TABLE private_owner (id TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO private_owner VALUES ('one','unchanged')")
        with closing(open_database(self.path, V7)) as db:
            return snapshot(db, include_projections=True), [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]

    def test_version_seven_rows_and_history_preserved_and_reopen_is_idempotent(self):
        before, history = self.baseline()
        for _ in range(2):
            with closing(open_database(self.path, V8)) as db:
                self.assertEqual(validate_schema(db, V8), 8)
                after = snapshot(db, include_projections=True)
                self.assertEqual(set(after) - set(before), ADDED)
                self.assertEqual({key: after[key] for key in before}, before)
                self.assertTrue(all(after[key] == [] for key in ADDED))
                self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")][:7], history)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(len(list(self.path.parent.glob("ledger.sqlite3.backup-v7-*"))), 1)

    def test_all_published_sql_digests_preserved(self):
        self.assertEqual(tuple((item.version, item.digest) for item in EXPERIMENT_SCHEMA.migrations[:6]), PUBLISHED_MIGRATIONS)
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[6].digest, "4119e9eb7ac3221e1df0b586b295a3b94b189a5f1256dd7c1af3b150849864ab")
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[7].sql, EVALUATION_INTERACTION_SQL)
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[7].digest, "6e807f2ae8d4452a2df831cc58741ba3a2febf4f5514247d8e51970ef7b3cce4")

    def test_interruption_rolls_back_all_three_tables_and_history(self):
        before, history = self.baseline()
        statements = _database_migrations._statements
        def interrupt(sql):
            for number, statement in enumerate(statements(sql), 1):
                yield statement
                if sql == EVALUATION_INTERACTION_SQL and number == 3:
                    raise KeyboardInterrupt("injected migration interruption")
        with patch("optpilot._database_migrations._statements", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                open_database(self.path, V8)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(validate_schema(db, V7), 7)
            self.assertEqual(snapshot(db, include_projections=True), before)
            self.assertEqual(db.execute("SELECT * FROM _optpilot_migrations ORDER BY version").fetchall(), history)
        with closing(open_database(self.path, V8)) as db:
            self.assertEqual(validate_schema(db, V8), 8)

    def test_missing_owners_cannot_create_message_or_request(self):
        with closing(open_database(self.path, V8)) as db:
            for sql in (
                "INSERT INTO evaluation_program_messages VALUES ('unknown','inbound','m',1,'missing',1)",
                "INSERT INTO evaluation_system_requests VALUES ('unknown','r','missing','op','missing','open',NULL,0,NULL)",
            ):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()


class EvaluationTrialMigrationTest(unittest.TestCase):
    def test_migration_nine_keeps_version_eight_data_and_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.sqlite3"
            with closing(open_database(path, V8)) as db, db:
                db.execute("INSERT INTO blobs VALUES ('retained',?)", (b"fixed bytes",))
                before = snapshot(db, include_projections=True)
                history = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
            for _ in range(2):
                with closing(open_database(path, V9)) as db:
                    self.assertEqual(validate_schema(db, V9), 9)
                    self.assertEqual(snapshot(db, include_projections=True), {**before, "evaluation_trial_submissions": []})
                    updated = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
                    self.assertEqual(updated[:8], history)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


    def test_migration_ten_keeps_version_nine_data_and_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.sqlite3"
            with closing(open_database(path, V9)) as db, db:
                db.execute("INSERT INTO blobs VALUES ('retained',?)", (b"fixed bytes",))
                before = snapshot(db, include_projections=True)
                history = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
            for _ in range(2):
                with closing(open_database(path, V10)) as db:
                    self.assertEqual(validate_schema(db, V10), 10)
                    self.assertEqual(snapshot(db, include_projections=True),
                                     {**before, "evaluation_trial_completions": [], "evaluation_trial_feedback_attempts": []})
                    updated = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
                    self.assertEqual(updated[:9], history)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


    def test_migration_eleven_keeps_version_ten_data_and_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.sqlite3"
            with closing(open_database(path, V10)) as db, db:
                db.execute("INSERT INTO blobs VALUES ('retained',?)", (b"fixed bytes",))
                before = snapshot(db, include_projections=True)
                history = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
            for _ in range(2):
                with closing(open_database(path, V11)) as db:
                    self.assertEqual(validate_schema(db, V11), 11)
                    self.assertEqual(snapshot(db, include_projections=True), {
                        **before, "evaluation_generator_publications": [], "evaluation_generator_finishes": [],
                        "evaluation_candidate_selections": [],
                    })
                    updated = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
                    self.assertEqual(updated[:10], history)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
