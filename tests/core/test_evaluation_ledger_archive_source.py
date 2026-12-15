"""Relational Evaluation snapshots preserve owned keys and reject mixed scope."""

from contextlib import closing
import hashlib
import sqlite3
import unittest
from unittest.mock import patch

import test_evaluation_activity_queries as activity_fixture

from optpilot import _evaluation_ledger_archive_source as source
from optpilot._evaluation_ledger_archive_snapshot import build_snapshot, validate_snapshot
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_store import register_definition
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.definition_validation import DEFINITION_SCHEMA


class EvaluationLedgerArchiveSourceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = activity_fixture.EvaluationActivityQueriesTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store, self.version = fixture.store, fixture.version
        interface = self.definition("scope-interface", "EnvironmentInterface", {"operations": {}, "events": {}})
        self.environment = self.definition("scope-environment", "Environment", {
            "environment_interface": interface, "implementation": fixture.document["spec"]["procedure"],
            "mode": "create", "config": None, "backends": {},
        })
        self.edit("""UPDATE evaluation_connections SET environment_version=?,disconnected_at=7,
                     termination_confirmed_at=8 WHERE connection_id='connection-a'""", (self.environment,))
        self.edit("""UPDATE evaluation_requests SET channel='adapter',scope_id='',actor_run_id=NULL
                     WHERE journal_id='request-a'""")
        self.edit("UPDATE evaluation_runs SET activity_ended_at=9,sealed_at=10,report_revision=2 WHERE id='a'")
        self.fixture.call("call-a")
        self.fixture.call("call-b", run="b")
        self.fixture.execution("execution-a")
        self.fixture.execution("inherited-a", links=[{"kind": "execution", "id": "execution-a"}])
        self.fixture.execution("execution-b", owners=("b",))
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_executions SET result_json=json_set(result_json,'$.usage',json('[]'))")
            self.report_blob = put_json(db, [{"value": 9007199254740993}])
            db.execute("DELETE FROM evaluation_reports WHERE evaluation_run_id='a'")
            for revision in (1, 2):
                db.execute("""INSERT INTO evaluation_reports
                    (evaluation_run_id,revision,rows_blob,rows_digest,result_json,triggered_at,finished_at)
                    VALUES ('a',?,?,'digest','{"aggregate":null}',6,7)""", (revision, self.report_blob))
            db.execute("""INSERT INTO evaluation_message_streams
                (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                VALUES ('sender-a',?,'system-a','connection-a',2),('sender-b',?,'system-b','connection-b',2)""",
                       (self.environment, self.version))
            db.execute("""INSERT INTO evaluation_message_records
                (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                VALUES ('record-a','system-a',1,3,'message-a','sender-a',1,?,'event'),
                       ('record-b','system-b',1,3,'message-b','sender-b',1,?,'event')""",
                       (fixture.blob, fixture.blob))
            db.execute("""INSERT INTO evaluation_requests
                (journal_id,channel,scope_id,request_id,evaluation_run_id,connection_id,method,params_blob,
                 content_digest,accepted_at)
                VALUES ('poll-a','adapter','','poll','a','connection-a','poll',?,'digest',4)""", (fixture.blob,))
            db.execute("INSERT INTO evaluation_callback_poll_proofs VALUES (7,'poll-a','connection-a',0,1,?,?,?,NULL)",
                       ("0" * 64, "1" * 64, "2" * 64))
            db.execute("INSERT INTO evaluation_callback_prefix_records VALUES ('connection-a',1,'record-a')")
            db.execute("INSERT INTO evaluation_callback_source_originals VALUES ('provider','native','{}')")
            db.execute("""INSERT INTO evaluation_callback_source_associations
                       VALUES ('connection-a','provider','native','record-a',1,NULL)""")
            db.execute("""INSERT INTO evaluation_callback_source_event_ids
                       VALUES ('connection-a','tick','identity','native',1,'record-a')""")

    def definition(self, artifact, kind, spec, **options):
        return register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec},
                                   artifact_id=artifact, **options)["ref"]

    def edit(self, sql, values=()):
        self.fixture.edit(sql, values)

    def snapshot(self, run="a"):
        return source.ledger_snapshot(self.store, self.version, run)

    def build(self):
        destination = self.fixture.root / "ledger.sqlite3"
        with self.snapshot() as (db, selection):
            build_snapshot(db, selection, destination)
        return destination

    def test_selects_original_keys_for_every_fact_table_in_one_read_only_transaction(self):
        path = self.store / "experiments.sqlite3"
        wal = path.with_name(path.name + "-wal")

        def digest(item):
            return hashlib.sha256(item.read_bytes() if item.exists() else b"").hexdigest()

        before = [digest(path), digest(wal)]
        with self.snapshot() as (db, selection):
            actual_tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name LIKE 'evaluation_%'"
            )}
            self.assertEqual(set(selection.tables), actual_tables - {
                "evaluation_activity_execution_scope", "evaluation_activity_execution_revision",
            })
            self.assertEqual(selection.tables["evaluation_runs"].keys, (("a",),))
            self.assertEqual(selection.tables["evaluation_reports"].keys, (("a", 1), ("a", 2)))
            self.assertEqual(selection.tables["evaluation_requests"].keys, (("request-a",), ("poll-a",)))
            self.assertEqual(selection.tables["evaluation_message_records"].keys, (("record-a",),))
            self.assertEqual(selection.tables["evaluation_executions"].keys, (("execution-a",), ("inherited-a",)))
            self.assertEqual(selection.tables["evaluation_callback_poll_proofs"].keys, ((7,),))
            self.assertEqual(selection.tables["evaluation_callback_prefix_records"].keys, (("connection-a", 1),))
            original = selection.tables["evaluation_callback_source_originals"]
            self.assertEqual(original.key_columns, ("provider_id", "source_id"))
            self.assertEqual(original.keys, (("provider", "native"),))
            self.assertIn(self.report_blob, selection.blob_roots)
            self.assertIn(self.environment, selection.version_roots)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM evaluation_reports")
        self.assertEqual([digest(path), digest(wal)], before)

    def test_rejects_unsealed_run(self):
        with self.assertRaisesRegex(ValueError, "sealed"), self.snapshot("b"):
            pass

    def test_rejects_shared_system(self):
        self.edit("UPDATE evaluation_connections SET system_id='system-a' WHERE connection_id='connection-b'")
        with self.assertRaisesRegex(ValueError, "shared system"), self.snapshot():
            pass

    def test_requires_confirmed_created_system_termination(self):
        self.edit("UPDATE evaluation_connections SET termination_confirmed_at=NULL WHERE connection_id='connection-a'")
        with self.assertRaisesRegex(ValueError, "confirmed terminated"), self.snapshot():
            pass

    def test_rejects_shared_and_unowned_execution_edges(self):
        self.fixture.execution("shared", owners=("a", "b"))
        with self.assertRaisesRegex(ValueError, "shared execution"), self.snapshot():
            pass
        self.edit("DELETE FROM evaluation_executions WHERE execution_id='shared'")
        self.fixture.execution("unscoped", owners=())
        self.fixture.execution("ambiguous", links=[{"kind": "evaluation_run", "id": "a"},
                                                   {"kind": "execution", "id": "unscoped"}])
        with self.assertRaisesRegex(ValueError, "ambiguous ownership"), self.snapshot():
            pass

    def test_rejects_ambiguous_request_and_foreign_parent(self):
        self.edit("UPDATE evaluation_requests SET evaluation_run_id=NULL WHERE journal_id='poll-a'")
        with self.assertRaisesRegex(ValueError, "request has foreign or ambiguous"), self.snapshot():
            pass
        self.edit("UPDATE evaluation_requests SET evaluation_run_id='a',parent_journal_id='request-b' "
                  "WHERE journal_id='poll-a'")
        with self.assertRaisesRegex(ValueError, "requests references missing or foreign"), self.snapshot():
            pass

    def test_rejects_callback_reference_to_another_runs_record(self):
        self.edit("UPDATE evaluation_callback_prefix_records SET record_id='record-b'")
        with self.assertRaisesRegex(ValueError, "prefix_records references missing or foreign"), self.snapshot():
            pass

    def test_rejects_typed_reference_to_another_runs_record(self):
        self.edit("UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id='measurement-a'",
                  (encode(["record-b"]),))
        with self.assertRaisesRegex(ValueError, "record_ids_json references a missing or foreign"), self.snapshot():
            pass

    def test_rejects_repeated_cost_first_reported_by_another_run(self):
        usage = {"cost_id": "foreign-cost", "meter": "time", "amount": 1, "record_ids": []}
        self.edit("INSERT INTO evaluation_usage VALUES ('foreign-cost',?,'digest','execution-b',4)",
                  (encode(usage),))
        self.edit("UPDATE evaluation_executions SET result_json=? WHERE execution_id='execution-a'",
                  (encode({"usage": [usage]}),))
        with self.assertRaisesRegex(ValueError, "result_json references a missing or foreign"), self.snapshot():
            pass

    def test_rejects_missing_report_revision(self):
        self.edit("DELETE FROM evaluation_reports WHERE evaluation_run_id='a' AND revision=1")
        with self.assertRaisesRegex(ValueError, "missing a completed report revision"), self.snapshot():
            pass

    def test_fails_when_the_catalog_or_references_exceed_their_budgets(self):
        with patch.object(source, "_MAX_ROWS", 2):
            with self.assertRaisesRegex(ValueError, "source catalog limit"), self.snapshot():
                pass
        with patch.object(source, "_MAX_REFERENCE_FIELD", 1):
            with self.assertRaisesRegex(ValueError, "reference size limit"), self.snapshot():
                pass

    def test_build_preserves_original_facts_and_transitive_content_only(self):
        resource_path = self.fixture.root / "evidence"
        resource_path.mkdir()
        child = resource_path / "source.txt"
        child.write_bytes(b"frozen runtime bytes")
        runtime_resource = freeze_directory(self.store, resource_path)["ref"]
        child_ref = freeze_file(self.store, child)["ref"]
        foreign_path = self.fixture.root / "foreign.txt"
        foreign_path.write_bytes(b"unrelated private bytes")
        foreign_blob = freeze_file(self.store, foreign_path)["ref"]
        unrelated = self.definition("unrelated", "EnvironmentInterface", {"operations": {}, "events": {}})
        environment = self.definition("scope-environment", "Environment", {
            "environment_interface": self.definition("scope-interface", "EnvironmentInterface",
                                                     {"operations": {}, "events": {}}),
            "implementation": self.fixture.document["spec"]["procedure"],
            "mode": "create", "config": {"different": True}, "backends": {},
        }, base_version=self.environment, summary="frozen derivation")
        self.edit("UPDATE evaluation_connections SET environment_version=? WHERE connection_id='connection-a'",
                  (environment,))
        self.edit("UPDATE evaluation_message_streams SET environment_version=? WHERE sender_id='sender-a'",
                  (environment,))
        with database(self.store) as db, transaction(db):
            evidence = put_json(db, {"archive": {"class": "Directory", "ref": runtime_resource}})
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id='poll-a'", (evidence,))
        self.edit("UPDATE evaluation_wall_time_windows SET started_at=99 WHERE evaluation_run_id='a'")
        original_result = '{"aggregate":1.00000000000000000001,"value":9007199254740993}'
        self.edit("UPDATE evaluation_reports SET result_json=? WHERE evaluation_run_id='a' AND revision=2",
                  (original_result,))
        snapshot_file = self.build()
        with closing(sqlite3.connect(snapshot_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            selection = validate_snapshot(db, run_id="a")
            self.assertEqual(selection.tables["evaluation_reports"].keys, (("a", 1), ("a", 2)))
            self.assertEqual(db.execute("SELECT result_json FROM evaluation_reports WHERE revision=2").fetchone()[0],
                             original_result)
            self.assertEqual(db.execute("SELECT started_at FROM evaluation_wall_time_windows").fetchone()[0], 99)
            self.assertEqual(tuple(db.execute("SELECT version,base,summary FROM version_derivations").fetchone()),
                             (environment, self.environment, "frozen derivation"))
            resources = {row[0] for row in db.execute("SELECT id FROM blobs")}
            self.assertTrue({evidence, runtime_resource, child_ref} <= resources)
            self.assertNotIn(foreign_blob, resources)
            self.assertIsNone(db.execute("SELECT 1 FROM versions WHERE id=?", (unrelated,)).fetchone())
            self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM evaluation_reports")

    def test_build_rejects_bad_blob_content_and_formal_credentials(self):
        with database(self.store) as db, transaction(db):
            blob = put_json(db, {"private": "original"})
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id='poll-a'", (blob,))
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b'{"private":"changed"}', blob))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.build()
        self.assertFalse((self.fixture.root / "ledger.sqlite3").exists())
        self.edit("UPDATE evaluation_requests SET params_blob=? WHERE journal_id='poll-a'", (self.fixture.blob,))
        self.edit("UPDATE evaluation_executions SET backend_binding_json=? WHERE execution_id='execution-a'",
                  (encode({"adapter": {}, "config": None, "credentials": {"token": "private"}}),))
        with self.assertRaisesRegex(ValueError, "empty formal .* credentials"):
            self.build()
        self.assertFalse((self.fixture.root / "ledger.sqlite3").exists())

    def test_validate_rejects_wrong_run_and_extra_schema_or_content(self):
        snapshot_file = self.build()
        with closing(sqlite3.connect(snapshot_file)) as db:
            with self.assertRaisesRegex(ValueError, "one requested sealed"):
                validate_snapshot(db, run_id="b")
            db.rollback()
            db.execute("PRAGMA query_only=OFF")
            blob = put_json(db, {"foreign": True})
            db.commit()
            with self.assertRaisesRegex(ValueError, "unexpected rows in blobs"):
                validate_snapshot(db, run_id="a")
            db.rollback()
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM blobs WHERE id=?", (blob,))
            db.execute("CREATE TABLE unexpected (key TEXT)")
            with self.assertRaisesRegex(ValueError, "unexpected SQLite schema objects"):
                validate_snapshot(db, run_id="a")
