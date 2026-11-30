"""Upgrade pre-migration v0.2 stores without losing frozen execution evidence."""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from optpilot._active_schemas import EXPERIMENT_SCHEMA, RESOURCE_SCHEMA, SSH_TARGET_SCHEMA
from optpilot._database_migrations import DatabaseSchemaError, Migration, open_database, validate_schema


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "active-databases-v0.2"
SCHEMAS = (EXPERIMENT_SCHEMA, RESOURCE_SCHEMA, SSH_TARGET_SCHEMA)


def snapshot(db):
    """Capture persisted values, including blobs, without migration metadata."""
    tables = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name NOT IN ('_optpilot_migrations','version_edges','review_versions',"
        "'query_trials','query_trial_versions') ORDER BY name"
    )]
    return {table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
            for table in tables}


class ActiveDatabaseMigrationsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def legacy(self, schema, *, optional=True):
        path = self.directory / (schema.name + ".sqlite3")
        script = (FIXTURES / (schema.name + ".sql")).read_text(encoding="utf-8")
        if schema is EXPERIMENT_SCHEMA and not optional:
            script = script[:script.index("CREATE TABLE IF NOT EXISTS manual_work")]
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(script)
            db.execute("CREATE TABLE user_notes (id TEXT PRIMARY KEY, text TEXT NOT NULL)")
            db.execute("INSERT INTO user_notes VALUES ('original', '用户注释; keep unchanged')")
            if schema is EXPERIMENT_SCHEMA:
                db.execute("INSERT INTO blobs VALUES ('sha256:frozen', ?)", (b"frozen\x00source\xff",))
                db.execute("INSERT INTO versions VALUES ('candidate', 'policy', 1, ?, 'original source')",
                           ('{"kind":"candidate","name":"Frozen policy","dependencies":[],"fileRefs":{}}',))
                db.execute("INSERT INTO versions VALUES ('derived', 'policy', 2, ?, NULL)",
                           ('{"kind":"candidate","name":"Derived policy","dependencies":[],"fileRefs":{}}',))
                db.execute("INSERT INTO version_derivations VALUES ('derived','candidate','Original summary','2026-01-01')")
                db.execute("INSERT INTO version_manifests VALUES ('candidate','exact-manifest-hash')")
                db.execute("INSERT INTO reviews VALUES ('review', '{\"id\":\"review\"}')")
                db.execute("INSERT INTO runs(id,review,state,created) VALUES ('run','review','succeeded','2026-01-01')")
                db.execute("INSERT INTO trials VALUES ('trial','run','candidate','instance',1,?)",
                           ('{"state":"succeeded","metrics":{"score":0},"evidence":{"receipt":"unchanged"}}',))
                db.execute("INSERT INTO trial_replays VALUES ('trial','trace-v1','digest',?)", (b'{"trace":[0,1]}',))
                db.execute("INSERT INTO resource_activities VALUES ('run','attempt','trial/1','owner','{}','{}',1)")
                if optional:
                    db.execute("INSERT INTO manual_work VALUES ('run','trial','completed','Li','measurement-1','{}')")
                    db.execute("INSERT INTO ssh_attempts VALUES ('run','trial',1,'lab','remote-job','succeeded')")
                    db.execute("INSERT INTO external_reports VALUES ('run','{}','{\"score\":0}')")
                    db.execute("INSERT INTO external_bindings VALUES ('run','candidate','Remote policy','candidate')")
                    db.execute("INSERT INTO external_trials VALUES ('run','remote-trial','{\"score\":0}')")
            elif schema is RESOURCE_SCHEMA:
                db.execute("INSERT INTO offers VALUES ('gpu','{\"capacity\":2}','2026-01-01')")
                db.execute("INSERT INTO owners VALUES ('owner','digest','{}','running',NULL,1)")
                db.execute("INSERT INTO allocations VALUES ('owner','worker','gpu','1','{}','history','2026-01-01','held','0',0)")
                db.execute("INSERT INTO evidence VALUES ('gpu','receipt','owner','worker','gpu','capacity','seat','{}','1',1,'2026-01-01',1)")
                db.execute("INSERT INTO durations VALUES ('owner','elapsed','history','{}','1.25','succeeded','2026-01-01')")
            else:
                db.execute("INSERT INTO targets VALUES ('lab','实验服务器','lab-alias','/opt/python/bin/python')")
        return path

    def test_legacy_stores_preserve_all_rows_and_make_private_recoverable_backups(self):
        for schema in SCHEMAS:
            with self.subTest(store=schema.name):
                path = self.legacy(schema)
                with closing(sqlite3.connect(path)) as db:
                    before = snapshot(db)
                with closing(open_database(path, schema)) as db:
                    self.assertEqual(validate_schema(db, schema), schema.version)
                    self.assertEqual(snapshot(db), before)
                    self.assertEqual([row[0] for row in db.execute(
                        "SELECT version FROM _optpilot_migrations ORDER BY version"
                    )], list(range(1, schema.version + 1)))
                backups = list(self.directory.glob(path.name + ".backup-v0-*.sqlite3"))
                self.assertEqual(len(backups), 1)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
                with closing(sqlite3.connect(backups[0])) as backup:
                    self.assertEqual(validate_schema(backup, schema), 0)
                    self.assertEqual(snapshot(backup), before)
                    self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
                with closing(open_database(path, schema)) as db:
                    self.assertEqual(snapshot(db), before)
                self.assertEqual(len(list(self.directory.glob(path.name + ".backup-*"))), 1)

    def test_unversioned_optional_tables_are_created_centrally(self):
        path = self.legacy(EXPERIMENT_SCHEMA, optional=False)
        with closing(open_database(path, EXPERIMENT_SCHEMA)) as db:
            for table in ("manual_work", "ssh_attempts", "external_reports", "external_bindings", "external_trials"):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT bytes FROM blobs").fetchone()[0], b"frozen\x00source\xff")

    def test_original_v0_2_evaluation_can_be_read_and_repeated_from_its_frozen_inputs(self):
        from optpilot import experiment

        store = self.directory / "records"
        store.mkdir()
        with closing(sqlite3.connect(store / "experiments.sqlite3")) as db:
            db.executescript((FIXTURES / "evaluation.sql").read_text(encoding="utf-8"))
            before = snapshot(db)
        with patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.directory / "resources")}):
            old = experiment.detail(store, "run-legacy-0-2")
            self.assertEqual(old["state"], "succeeded")
            self.assertEqual(old["trials"][0]["metrics"], {"score": 6})
            self.assertEqual(old["trials"][0]["evidence"], {"receipt": "legacy-evidence"})
            with closing(sqlite3.connect(store / "experiments.sqlite3")) as db:
                after = snapshot(db)
                self.assertEqual({table: after[table] for table in before}, before)
            # No working project or grader exists here. Only the v0.2 frozen
            # source and review can supply this new execution's inputs.
            repeated = experiment.execute(store, old["reviewId"], "run-after-upgrade")
            self.assertEqual(repeated["state"], "succeeded", repeated.get("error"))
            self.assertEqual(repeated["trials"][0]["metrics"], {"score": 6})
            self.assertEqual(repeated["usedVersionIds"], old["usedVersionIds"])
            self.assertEqual(experiment.detail(store, old["id"])["trials"], old["trials"])

    def test_backup_includes_committed_wal_pages(self):
        path = self.legacy(EXPERIMENT_SCHEMA)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO user_notes VALUES ('in-wal','committed after checkpoint')")
            writer.commit()
            self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
            with closing(open_database(path, EXPERIMENT_SCHEMA, wal=True)) as db:
                self.assertEqual(db.execute("SELECT text FROM user_notes WHERE id='in-wal'").fetchone()[0],
                                 "committed after checkpoint")
        backup = next(self.directory.glob(path.name + ".backup-v0-*.sqlite3"))
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT text FROM user_notes WHERE id='in-wal'").fetchone()[0],
                             "committed after checkpoint")

    def test_new_databases_do_not_create_backups(self):
        for schema in SCHEMAS:
            path = self.directory / (schema.name + ".sqlite3")
            with closing(open_database(path, schema)) as db:
                self.assertEqual(validate_schema(db, schema), schema.version)
        self.assertFalse(list(self.directory.glob("*.backup-*")))

    def test_newer_databases_are_refused_before_journal_or_schema_changes(self):
        for schema in SCHEMAS:
            with self.subTest(store=schema.name):
                path = self.directory / (schema.name + ".sqlite3")
                with closing(sqlite3.connect(path)) as db:
                    db.execute("CREATE TABLE future_data (payload BLOB)")
                    db.execute(f"PRAGMA user_version={schema.version + 1}")
                before = path.read_bytes()
                with self.assertRaisesRegex(DatabaseSchemaError, "newer than supported"):
                    open_database(path, schema, wal=True)
                self.assertEqual(path.read_bytes(), before)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.assertFalse(list(self.directory.glob("*.backup-*")))

    def test_legacy_validation_is_read_only_for_doctor(self):
        path = self.legacy(EXPERIMENT_SCHEMA)
        before = path.read_bytes()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(validate_schema(db, EXPERIMENT_SCHEMA), 0)
            self.assertFalse(db.in_transaction)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.directory.glob("*.backup-*")))

    def test_project_graph_remains_readable_when_shared_registry_is_newer(self):
        from optpilot.experiment_resources import graph_resources

        project = self.legacy(EXPERIMENT_SCHEMA)
        registry = self.legacy(RESOURCE_SCHEMA)
        with closing(sqlite3.connect(registry)) as db:
            db.execute(f"PRAGMA user_version={RESOURCE_SCHEMA.version + 1}")
        before = registry.read_bytes()
        with patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.directory)}):
            with closing(open_database(project, EXPERIMENT_SCHEMA)) as db:
                self.assertEqual(graph_resources(db), {"run": {"items": [], "unavailable": True}})
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(list(self.directory.glob(registry.name + ".backup-*")))

    def test_rejects_incompatible_legacy_structure_without_stamping_or_backup(self):
        path = self.directory / "experiments.sqlite3"
        script = (FIXTURES / "experiments.sql").read_text(encoding="utf-8").replace(
            "source_card TEXT, UNIQUE(artifact,revision)", "source_card TEXT"
        )
        with closing(sqlite3.connect(path)) as db:
            db.executescript(script)
        before = path.read_bytes()
        with self.assertRaisesRegex(DatabaseSchemaError, "layout for 'versions'"):
            open_database(path, EXPERIMENT_SCHEMA)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.directory.glob("*.backup-*")))

    def test_rejects_unrelated_database_and_invalid_foreign_keys(self):
        path = self.directory / "unrelated.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE other_application (id TEXT)")
        with self.assertRaisesRegex(DatabaseSchemaError, "missing owned objects"):
            open_database(path, RESOURCE_SCHEMA)
        path = self.legacy(EXPERIMENT_SCHEMA)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE runs SET review='missing'")
        before = path.read_bytes()
        with self.assertRaisesRegex(DatabaseSchemaError, "invalid references"):
            open_database(path, EXPERIMENT_SCHEMA)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.directory.glob("*.backup-*")))

    def test_failed_upgrade_rolls_back_all_pending_ddl_and_version_history(self):
        path = self.legacy(EXPERIMENT_SCHEMA)
        with closing(sqlite3.connect(path)) as db:
            before = snapshot(db)
        broken = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations + (
            Migration(EXPERIMENT_SCHEMA.version + 1, "CREATE TABLE upgrade_marker (id TEXT); INSERT INTO nonexistent_table VALUES (1);"),
        ))
        with self.assertRaises(sqlite3.OperationalError):
            open_database(path, broken)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(validate_schema(db, EXPERIMENT_SCHEMA), 0)
            self.assertEqual(snapshot(db), before)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='upgrade_marker'").fetchone())
        self.assertEqual(len(list(self.directory.glob(path.name + ".backup-v0-*.sqlite3"))), 1)

    def test_backup_failure_prevents_schema_changes(self):
        path = self.legacy(SSH_TARGET_SCHEMA)
        before = path.read_bytes()
        with patch("optpilot._database_migrations._backup", side_effect=OSError("No space left for backup")):
            with self.assertRaisesRegex(OSError, "No space"):
                open_database(path, SSH_TARGET_SCHEMA)
        self.assertEqual(path.read_bytes(), before)

    def test_ordered_future_upgrade_and_downgrade_refusal(self):
        path = self.directory / "experiments.sqlite3"
        with closing(open_database(path, EXPERIMENT_SCHEMA)) as db, db:
            db.execute("INSERT INTO reviews VALUES ('frozen','{\"unchanged\":true}')")
        newer = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations + (
            Migration(EXPERIMENT_SCHEMA.version + 1, "CREATE TABLE upgrade_marker (id TEXT PRIMARY KEY);"),
        ))
        with closing(open_database(path, newer)) as db:
            self.assertEqual(validate_schema(db, newer), newer.version)
            self.assertEqual(db.execute("SELECT spec FROM reviews").fetchone()[0], '{"unchanged":true}')
            self.assertEqual([row[0] for row in db.execute("SELECT version FROM _optpilot_migrations ORDER BY version")],
                             list(range(1, newer.version + 1)))
        self.assertEqual(len(list(self.directory.glob(path.name + f".backup-v{EXPERIMENT_SCHEMA.version}-*.sqlite3"))), 1)
        with self.assertRaisesRegex(DatabaseSchemaError, "newer than supported"):
            open_database(path, EXPERIMENT_SCHEMA)

    def test_migration_history_rejects_changed_sql_and_wrong_store(self):
        path = self.directory / "experiments.sqlite3"
        with closing(open_database(path, EXPERIMENT_SCHEMA)):
            pass
        changed = replace(EXPERIMENT_SCHEMA, migrations=(
            Migration(1, EXPERIMENT_SCHEMA.migrations[0].sql + "\n"), *EXPERIMENT_SCHEMA.migrations[1:],
        ))
        with self.assertRaisesRegex(DatabaseSchemaError, "migration history differs"):
            open_database(path, changed)
        with self.assertRaisesRegex(DatabaseSchemaError, "migration history differs"):
            open_database(path, replace(EXPERIMENT_SCHEMA, name="wrong-store"))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM _optpilot_migrations WHERE version=1")
        with self.assertRaisesRegex(DatabaseSchemaError, "migration history differs"):
            open_database(path, EXPERIMENT_SCHEMA)

    def test_concurrent_first_openers_share_one_upgrade_and_backup(self):
        path = self.legacy(EXPERIMENT_SCHEMA)
        barrier = Barrier(4)

        def upgrade(number):
            barrier.wait(timeout=5)
            with closing(open_database(path, EXPERIMENT_SCHEMA, wal=True, timeout=5)) as db, db:
                db.execute("INSERT INTO user_notes VALUES (?, ?)", (str(number), "after upgrade"))
                return validate_schema(db, EXPERIMENT_SCHEMA)

        with ThreadPoolExecutor(4) as workers:
            self.assertEqual(list(workers.map(upgrade, range(4))), [EXPERIMENT_SCHEMA.version] * 4)
        backups = list(self.directory.glob(path.name + ".backup-v0-*.sqlite3"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 1)
        with closing(open_database(path, EXPERIMENT_SCHEMA)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 5)


if __name__ == "__main__":
    unittest.main()
