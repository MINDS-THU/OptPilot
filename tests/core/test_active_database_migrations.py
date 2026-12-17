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
from optpilot import _database_migrations
from optpilot._database_migrations import DatabaseSchemaError, Migration, open_database, validate_schema


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "active-databases-v0.2"
SCHEMAS = (EXPERIMENT_SCHEMA, RESOURCE_SCHEMA, SSH_TARGET_SCHEMA)
VERSION_SIX_SCHEMA = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:6])
EVALUATION_TABLES = frozenset({
    "measurement_replays",
    "evaluation_runs", "evaluation_candidate_runs", "evaluation_actors", "evaluation_requests",
    "evaluation_systems", "evaluation_connections", "evaluation_message_streams", "evaluation_message_records",
    "evaluation_measurements", "evaluation_control_assignments", "evaluation_calls", "evaluation_computations",
    "evaluation_scores", "evaluation_executions", "evaluation_usage", "evaluation_reports",
    "evaluation_evidence_issues", "evaluation_system_requests", "evaluation_reply_handles", "evaluation_program_messages",
    "evaluation_trial_submissions", "evaluation_trial_completions", "evaluation_trial_feedback_attempts",
    "evaluation_generator_publications", "evaluation_generator_finishes", "evaluation_candidate_selections",
    "evaluation_wall_time_windows", "evaluation_usage_allocations", "evaluation_budget_reservations",
    "evaluation_callback_stream_connections",
    "evaluation_wall_time_program_ends", "evaluation_execution_uses",
    "evaluation_callback_poll_proofs", "evaluation_callback_prefix_records",
    "evaluation_callback_source_originals", "evaluation_callback_source_associations",
    "evaluation_callback_source_event_ids", "evaluation_activity_execution_scope",
    "evaluation_activity_execution_revision",
})
INITIAL_PROJECTIONS = {"evaluation_activity_execution_revision": [(1, 0)]}


def snapshot(db, *, include_projections=False):
    """Capture persisted values, including blobs, without migration metadata."""
    excluded = "'_optpilot_migrations'"
    if not include_projections:
        excluded += ",'version_edges','review_versions','query_trials','query_trial_versions'"
    tables = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' "
        f"AND name NOT LIKE 'sqlite_%' AND name NOT IN ({excluded}) ORDER BY name"
    )]
    order = {
        "evaluation_execution_uses": "measurement_id,ordinal",
        "evaluation_callback_prefix_records": "connection_id,offset",
        "evaluation_callback_source_originals": "provider_id,source_id",
        "evaluation_callback_source_associations": "connection_id,source_id",
        "evaluation_callback_source_event_ids": "connection_id,event,identity_field,native_id,position",
    }
    return {table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}" ORDER BY {order.get(table, "rowid")}')]
            for table in tables}


class ActiveDatabaseMigrationsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def assert_preserved_rows_and_empty_new_tables(self, before, after, new_tables):
        self.assertEqual(set(after) - set(before), new_tables)
        self.assertEqual({table: after[table] for table in before}, before)
        self.assertEqual({table: after[table] for table in new_tables},
                         {table: INITIAL_PROJECTIONS.get(table, []) for table in new_tables})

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

    def populated_version_six(self, filename):
        from optpilot._content_identity import BlobRef
        from optpilot._experiment_store import DEFINITION_RECORD_FORMAT, persist_version
        from optpilot.definition_validation import DEFINITION_SCHEMA

        path = self.legacy(EXPERIMENT_SCHEMA).rename(self.directory / filename)
        content = b"fixed definition resource\x00\xff"
        record = {
            "format": DEFINITION_RECORD_FORMAT,
            "id": "fixed-interface",
            "name": "Fixed interface",
            "kind": "EnvironmentInterface",
            "document": {
                "$schema": DEFINITION_SCHEMA, "kind": "EnvironmentInterface",
                "spec": {"operations": {}, "events": {}},
            },
            "dependencies": [],
        }
        with closing(open_database(path, VERSION_SIX_SCHEMA, wal=True)) as db, db:
            persist_version(db, record, {str(BlobRef.from_bytes(content)): content})
        return path

    def test_populated_version_six_upgrade_preserves_all_rows_and_private_backup(self):
        path = self.populated_version_six("populated-v6.sqlite3")
        with closing(open_database(path, VERSION_SIX_SCHEMA)) as db:
            before = snapshot(db, include_projections=True)
            history = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
            self.assertEqual(validate_schema(db, VERSION_SIX_SCHEMA), 6)
            self.assertTrue(before["blobs"])
            self.assertTrue(before["query_trials"])
            self.assertFalse(EVALUATION_TABLES & before.keys())
        with closing(open_database(path, EXPERIMENT_SCHEMA, wal=True)) as db:
            self.assertEqual(validate_schema(db, EXPERIMENT_SCHEMA), EXPERIMENT_SCHEMA.version)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assert_preserved_rows_and_empty_new_tables(
                before, snapshot(db, include_projections=True), EVALUATION_TABLES
            )
            after_history = [tuple(row) for row in db.execute("SELECT * FROM _optpilot_migrations ORDER BY version")]
            self.assertEqual(after_history[:6], history)
            self.assertEqual(after_history[6][:3], (7, "experiments", EXPERIMENT_SCHEMA.migrations[6].digest))
            self.assertEqual(len(after_history), EXPERIMENT_SCHEMA.version)
        backups = list(self.directory.glob(path.name + ".backup-v6-*.sqlite3"))
        self.assertEqual(len(backups), 1)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(validate_schema(backup, VERSION_SIX_SCHEMA), 6)
            self.assertEqual(snapshot(backup, include_projections=True), before)
            self.assertEqual(backup.execute("SELECT * FROM _optpilot_migrations ORDER BY version").fetchall(), history)
            self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
        with closing(open_database(path, EXPERIMENT_SCHEMA)) as db:
            self.assert_preserved_rows_and_empty_new_tables(
                before, snapshot(db, include_projections=True), EVALUATION_TABLES
            )
        self.assertEqual(list(self.directory.glob(path.name + ".backup-v6-*.sqlite3")), backups)

    def test_interrupted_version_seven_rolls_back_ddl_and_reopens_from_version_six(self):
        statements = _database_migrations._statements
        migration_sql = EXPERIMENT_SCHEMA.migrations[6].sql
        last_statement = len(list(statements(migration_sql)))
        # Interrupt both partway through DDL and after its last statement,
        # before migration history/user_version can be committed.
        for stop_after in (2, last_statement):
            with self.subTest(stop_after=stop_after):
                path = self.populated_version_six(f"interrupted-v7-{stop_after}.sqlite3")
                with closing(open_database(path, VERSION_SIX_SCHEMA)) as db:
                    before = snapshot(db, include_projections=True)
                    history = [tuple(row) for row in db.execute(
                        "SELECT * FROM _optpilot_migrations ORDER BY version"
                    )]
                    objects = [tuple(row) for row in db.execute(
                        "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY name"
                    )]

                def interrupted(script):
                    for number, statement in enumerate(statements(script), 1):
                        yield statement
                        if script == migration_sql and number == stop_after:
                            raise KeyboardInterrupt("Simulated migration interruption")

                with patch("optpilot._database_migrations._statements", side_effect=interrupted):
                    with self.assertRaisesRegex(KeyboardInterrupt, "Simulated migration interruption"):
                        open_database(path, EXPERIMENT_SCHEMA, wal=True)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(validate_schema(db, VERSION_SIX_SCHEMA), 6)
                    self.assertEqual(snapshot(db, include_projections=True), before)
                    self.assertEqual(db.execute("SELECT * FROM _optpilot_migrations ORDER BY version").fetchall(),
                                     history)
                    self.assertEqual(db.execute(
                        "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY name"
                    ).fetchall(), objects)
                backups = list(self.directory.glob(path.name + ".backup-v6-*.sqlite3"))
                self.assertEqual(len(backups), 1)
                with closing(sqlite3.connect(backups[0])) as backup:
                    self.assertEqual(validate_schema(backup, VERSION_SIX_SCHEMA), 6)
                    self.assertEqual(snapshot(backup, include_projections=True), before)
                with closing(open_database(path, VERSION_SIX_SCHEMA)) as db:
                    self.assertEqual(snapshot(db, include_projections=True), before)
                with closing(open_database(path, EXPERIMENT_SCHEMA)) as db:
                    self.assertEqual(validate_schema(db, EXPERIMENT_SCHEMA), EXPERIMENT_SCHEMA.version)
                    self.assert_preserved_rows_and_empty_new_tables(
                        before, snapshot(db, include_projections=True), EVALUATION_TABLES
                    )
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_legacy_stores_preserve_all_rows_and_make_private_recoverable_backups(self):
        for schema in SCHEMAS:
            with self.subTest(store=schema.name):
                path = self.legacy(schema)
                with closing(sqlite3.connect(path)) as db:
                    before = snapshot(db)
                with closing(open_database(path, schema)) as db:
                    self.assertEqual(validate_schema(db, schema), schema.version)
                    new_tables = EVALUATION_TABLES if schema is EXPERIMENT_SCHEMA else frozenset()
                    self.assert_preserved_rows_and_empty_new_tables(before, snapshot(db), new_tables)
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
                    self.assert_preserved_rows_and_empty_new_tables(before, snapshot(db), new_tables)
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

    def test_reopen_validates_current_ddl_after_a_successful_open(self):
        path = self.directory / "experiments.sqlite3"
        with closing(open_database(path, EXPERIMENT_SCHEMA, wal=True)):
            pass
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE evaluation_runs ADD COLUMN unexpected TEXT")
        with self.assertRaisesRegex(DatabaseSchemaError, "database layout for 'evaluation_runs'"):
            open_database(path, EXPERIMENT_SCHEMA, wal=True)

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
