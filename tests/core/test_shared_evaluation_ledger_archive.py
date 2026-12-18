"""Closed shared Callback evidence, explicit export scope and offline transfer."""

import hashlib
import sqlite3
import unittest

import test_evaluation_records as fixtures
from optpilot import evaluation_ledger_archive as archive
from optpilot._content_identity import request_digest
from optpilot._evaluation_records import close_connection, register_callback_message_stream, register_connection
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.evaluation_queries import evaluation_report


class SharedLedgerArchiveTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture = fixtures.EvaluationRecordsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store, self.root = fixture.store, fixture.root
        self.create = fixture.save_environment("shared-create", mode="create")
        self.connect = fixture.save_environment("shared-connect", config={"system_id": "system"})
        self.runs = [(fixture.save_evaluation("creator", self.create), "creator"),
                     (fixture.save_evaluation("peer", self.connect), "peer")]
        self.binding = {"provider_id": "provider", "deployment": {
            "format": "optpilot.callback-adapter-host.v1", "environment_version": self.create}}
        for version, run in self.runs:
            fixture.launch(run, version)
        self.opens = {}
        for run, environment, mode, config in (
            ("creator", self.create, "create", None), ("peer", self.connect, "connect", {"system_id": "system"}),
        ):
            journal = fixture.request("open", {"mode": mode, "config": config, "initial": None, "events": ["sensor"]},
                {"system_id": "system", "connection_id": run, "coordinator_id": "coordinator",
                 "clock_mode": "external", "boundary": fixtures.boundary()}, run=run, environment=environment)
            fixture.mark_callback_wire(journal, self.binding)
            register_connection(self.store, open_journal_id=journal,
                adapter_description={**fixture.description, "configuration_schema": True},
                resolution=self.binding, at=4)
            self.opens[run] = journal
            register_callback_message_stream(self.store, connection_id=run, sender_id=run + "-sender",
                                              coordinator_id="coordinator", at=5)
            poll = fixture.poll([fixtures.message(sender=run + "-sender")], connection=run, run=run,
                                environment=environment, cursor="callback:provider:" + run + ":1")
            fixture.mark_callback_wire(poll, self.binding)
            fixture.ingest(poll)
        for run, environment, action, at in (("peer", self.connect, "disconnect", 8),
                                              ("creator", self.create, "terminate", 10)):
            journal = fixture.request("close", {"connection_id": run, "action": action},
                {"disconnected": True, "terminated": action == "terminate"}, connection=run,
                run=run, environment=environment, at=at)
            fixture.mark_callback_wire(journal, self.binding)
            close_connection(self.store, close_journal_id=journal, coordinator_id="coordinator", at=at + 1)
        # The fixture uses real open, poll, and close ledger APIs. Supply the
        # finished report and seal observations without starting Procedures.
        with database(self.store) as db, transaction(db):
            for _, run in self.runs:
                rows = [{"value": 17 if run == "creator" else 21}]
                blob = put_json(db, rows)
                db.execute("DELETE FROM evaluation_reports WHERE evaluation_run_id=?", (run,))
                db.execute("""INSERT INTO evaluation_reports
                    (evaluation_run_id,revision,rows_blob,rows_digest,result_json,triggered_at,finished_at)
                    VALUES (?,1,?,?,?,11,12)""", (run, blob, request_digest(rows), encode({"rows": rows})))
                db.execute("""UPDATE evaluation_runs SET activity_ended_at=13,sealed_at=14,report_revision=1
                    WHERE id=?""", (run,))

    def edit(self, sql, values=()):
        with database(self.store) as db, transaction(db):
            db.execute(sql, values)

    def test_round_trip_original_shared_records_and_separate_reports(self):
        source = self.store / "experiments.sqlite3"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        target = self.root / "snapshot.sqlite3"
        preview = archive.preview_shared(self.store, self.runs)
        self.assertEqual(preview["tables"]["evaluation_systems"], 1)
        self.assertEqual(preview["tables"]["evaluation_message_records"], 2)
        self.assertEqual(preview["tables"]["evaluation_runs"], 2)
        with self.assertRaisesRegex(ValueError, "shared system|missing or foreign"):
            archive.preview(self.store, *self.runs[0])
        with self.assertRaisesRegex(ValueError, "include-private"):
            archive.export_shared(self.store, self.runs, target)
        expected = {run: evaluation_report(self.store, version, run, revision=1) for version, run in self.runs}
        result = archive.export_shared(self.store, list(reversed(self.runs)), target, include_private=True)
        sha256 = result["sha256"]
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
        self.store.rename(self.root / "removed-source")
        restored = self.root / "restored.sqlite3"
        archive.restore_shared(target, restored, sha256=sha256)
        self.assertEqual(target.read_bytes(), restored.read_bytes())
        target.unlink()
        with archive.open_shared_read_only(restored, sha256=sha256) as (db, metadata):
            self.assertEqual(metadata["format"], archive.SHARED_FORMAT)
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_message_records").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_runs").fetchone()[0], 2)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM evaluation_runs")
        for _, run in self.runs:
            self.assertEqual(archive.report_shared(restored, sha256=sha256, run_id=run, revision=1), expected[run])
        with self.assertRaisesRegex(ValueError, "Unknown Evaluation run"):
            archive.report_shared(restored, sha256=sha256, run_id="foreign", revision=1)
        with self.assertRaisesRegex(ValueError, "one requested sealed"):
            archive.inspect(restored, sha256=sha256)

    def test_rejects_incomplete_pair_and_unclosed_connection(self):
        with self.assertRaisesRegex(ValueError, "exactly two explicit"):
            archive.preview_shared(self.store, self.runs[:1])
        with self.assertRaisesRegex(ValueError, "distinct"):
            archive.preview_shared(self.store, [self.runs[0], self.runs[0]])
        self.edit("UPDATE evaluation_runs SET sealed_at=NULL WHERE id='peer'")
        with self.assertRaisesRegex(ValueError, "sealed"):
            archive.preview_shared(self.store, self.runs)
        self.edit("UPDATE evaluation_runs SET sealed_at=14 WHERE id='peer'")
        self.edit("UPDATE evaluation_connections SET disconnected_at=NULL WHERE connection_id='peer'")
        with self.assertRaisesRegex(ValueError, "disconnected peer"):
            archive.preview_shared(self.store, self.runs)

    def test_rejects_cross_run_reference_and_changed_provider(self):
        # Use a regular poll as the cross-run journal edge, leaving the fixed
        # open digest intact so the ownership check itself must reject it.
        self.edit("""UPDATE evaluation_requests SET parent_journal_id=?
            WHERE evaluation_run_id='creator' AND method='poll'""", (self.opens["peer"],))
        with self.assertRaisesRegex(ValueError, "references a foreign run"):
            archive.preview_shared(self.store, self.runs)
        self.edit("UPDATE evaluation_requests SET parent_journal_id=NULL WHERE method='poll'")
        self.edit("""UPDATE evaluation_connections SET resolution_json=json_set(resolution_json,'$.provider_id','foreign')
            WHERE connection_id='peer'""")
        with self.assertRaisesRegex(ValueError, "Callback open receipt"):
            archive.preview_shared(self.store, self.runs)
