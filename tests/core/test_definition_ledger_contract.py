"""The selected SQL encoding and production migration 7 remain byte-identical.

These tests exercise SQLite keys, references and transactions only. Content
comparison, idempotent replay, typed versions and immutable terminal returns
remain responsibilities of the PR-03 transactional ledger implementation.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._content_identity import BlobRef, canonical_json_bytes, request_digest
from optpilot._database_migrations import open_database
from optpilot._evaluation_schema import EVALUATION_LEDGER_V1_SQL


ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = ROOT / "docs/design/abstraction/implementation/ledger-v1.md"
FIXTURE = ROOT / "tests/fixtures/definition-v1/ledger-v1.sql"
PUBLISHED_MIGRATIONS = (
    (1, "5f7ba31cd69d879af14f62920b48f36acfd6c90f5e76ca92a0d40dfeed8da761"),
    (2, "8bd08169f81ba87234bdd19fef1e104ae0f8098a3cd1ec41c4daf12880049cbd"),
    (3, "1845395672e523686ba6e39e0cad7adc0e3e9536a0425abd5f147602618d1369"),
    (4, "9074db7768e665e53a6ada36759eadd280155490b7496eeffc22289d744c8d77"),
    (5, "f76e765182a4e1eff9fbc19e8020c38f27d7f06484386dcdbc5f437feef34a54"),
    (6, "8479a58e364426105af4f9aef3bb6b49a418d3196664e8440f4178ed4223caaf"),
)
VERSION_SIX_SCHEMA = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:6])
BOUNDARY = {"position": 1, "wall_time": 4, "system_time": 0}


def encode(value):
    return canonical_json_bytes(value).decode("utf-8")


class DefinitionLedgerContractTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = open_database(Path(temporary.name) / "experiments.sqlite3", VERSION_SIX_SCHEMA)
        self.addCleanup(self.db.close)
        self.active_tables = self._tables()
        self.migration_history = [tuple(row) for row in self.db.execute(
            "SELECT * FROM _optpilot_migrations ORDER BY version"
        )]
        self.db.executescript(FIXTURE.read_text(encoding="utf-8"))
        # These opaque version rows test SQL references, not authored-object validity.
        for kind in ("evaluation", "candidate", "task", "instance", "environment"):
            self._insert("versions", id="v-" + kind, artifact=kind, revision=1, spec="{}")
        self.params_blob = self._blob({})
        self.null_blob = self._blob(None)
        self.db.commit()

    def _tables(self):
        return {row[0] for row in self.db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}

    def _insert(self, table, **values):
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        self.db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))

    def _blob(self, value):
        content = canonical_json_bytes(value)
        identity = str(BlobRef.from_bytes(content))
        self.db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (identity, content))
        return identity

    def _evaluation(self, identity):
        self._insert(
            "evaluation_runs", id=identity, evaluation_version="v-evaluation",
            runtime_json=encode({"backends": {}, "participants": {}}), resolution_json="{}",
            allocated_at=1, admitted_at=2,
        )
        actor = identity + ":procedure"
        self._insert(
            "evaluation_actors", run_id=actor, evaluation_run_id=identity,
            role="procedure", managed=0, definition_version="v-evaluation",
            definition_pointer="/procedure", options_json="null", resolution_json="{}", admitted_at=2,
        )
        self.db.execute("UPDATE evaluation_runs SET procedure_run_id=? WHERE id=?", (actor, identity))
        return actor

    def _candidate(self, evaluation, identity):
        self._insert(
            "evaluation_candidate_runs", id=identity, evaluation_run_id=evaluation,
            participant="participant", candidate_version="v-candidate", task_version="v-task", created_at=3,
        )
        actor = identity + ":binding"
        self._insert(
            "evaluation_actors", run_id=actor, evaluation_run_id=evaluation, role="candidate",
            managed=1, participant="participant", candidate_run_id=identity, binding="recipe",
            definition_version="v-candidate", definition_pointer="/implementations/0/bindings/recipe",
            options_json="null", resolution_json="{}", admitted_at=3,
        )
        return actor

    def _request(self, identity, *, evaluation="eval-a", actor="eval-a:procedure", **overrides):
        values = {
            "journal_id": identity, "channel": "service", "scope_id": actor,
            "request_id": identity, "evaluation_run_id": evaluation, "actor_run_id": actor,
            "method": "score", "params_blob": self.params_blob, "content_digest": request_digest({}),
            "accepted_at": 4,
        }
        values.update(overrides)
        self._insert("evaluation_requests", **values)

    def _connection(self, evaluation, identity, *, system="shared-system"):
        if not self.db.execute("SELECT 1 FROM evaluation_systems WHERE system_id=?", (system,)).fetchone():
            self._insert(
                "evaluation_systems", system_id=system, coordinator_id="coordinator",
                clock_mode="external", boundary_json=encode(BOUNDARY), first_seen_at=3,
            )
        journal = "open:" + identity
        self._request(
            journal, evaluation=evaluation, actor=evaluation + ":procedure",
            channel="adapter", scope_id="", method="open", environment_version="v-environment",
        )
        self._insert(
            "evaluation_connections", connection_id=identity, evaluation_run_id=evaluation,
            environment_version="v-environment", system_id=system, open_journal_id=journal,
            initial_blob=self.null_blob, events_json="[]", adapter_description_json="{}",
            resolution_json="{}", session_json=encode({
                "connection_id": identity, "system_id": system, "coordinator_id": "coordinator",
                "clock_mode": "external", "boundary": BOUNDARY,
            }), opened_at=3,
        )
        self.db.execute("UPDATE evaluation_requests SET connection_id=? WHERE journal_id=?", (identity, journal))

    def _measurement(self, evaluation, identity, candidate, connection, *, records=()):
        submission = {
            "submission_id": "submission:" + identity, "participant": "participant", "purpose": "final",
            "candidate_run_id": candidate, "instance": "v-instance", "connection_id": connection,
        }
        self._insert(
            "evaluation_measurements", measurement_id=identity, submission_id=submission["submission_id"],
            submission_blob=self._blob(submission), submission_digest=request_digest(submission),
            evaluation_run_id=evaluation, participant="participant", purpose="final",
            task_instance_version="v-instance", candidate_version="v-candidate", candidate_run_id=candidate,
            connection_id=connection, status="running", start_json=encode(BOUNDARY),
            record_ids_json=encode(list(records)), created_at=4, updated_at=4,
        )

    def _assignment(self, identity, measurement, actor):
        self._insert(
            "evaluation_control_assignments", assignment_id=identity, measurement_id=measurement,
            source_key="candidate:recipe", actor_run_id=actor, revision=1, active=1,
            control_blob=self.null_blob, granted_scope_json="{}", confirmed_boundary_json=encode(BOUNDARY),
        )

    def _execution(self, identity, backend, submission):
        self._insert(
            "evaluation_executions", execution_id=identity, backend_id=backend, submission_id=submission,
            backend_binding_json="{}", backend_description_json="{}", input_blob=self.params_blob,
            prepared_json=encode({"ready": True, "issues": [], "request": {}, "estimates": {}, "versions": []}),
            request_blob=self.params_blob, request_digest=request_digest({}), versions_json="[]",
            state_json=encode({"status": "submitted", "uncertainty": True, "native": None}),
            result_json=encode({"status": "pending", "usage": [], "issues": []}),
            links_json="[]", created_at=4, updated_at=4,
        )

    def test_sql_fixture_document_and_production_migration_are_identical(self):
        blocks = re.findall(r"```sql\n(.*?)\n```", DOCUMENT.read_text(encoding="utf-8"), flags=re.S)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(FIXTURE.read_text(encoding="utf-8"), blocks[0] + "\n")
        self.assertEqual(EVALUATION_LEDGER_V1_SQL, blocks[0] + "\n")
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[6].sql, EVALUATION_LEDGER_V1_SQL)
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[6].digest,
                         "4119e9eb7ac3221e1df0b586b295a3b94b189a5f1256dd7c1af3b150849864ab")
        self.assertEqual(len(self._tables() - self.active_tables), 17)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_published_migrations_are_unchanged_and_fixture_uses_version_six_baseline(self):
        self.assertEqual(tuple((migration.version, migration.digest) for migration in EXPERIMENT_SCHEMA.migrations[:6]),
                         PUBLISHED_MIGRATIONS)
        self.assertEqual(EXPERIMENT_SCHEMA.legacy_version, 2)
        self.assertEqual(EXPERIMENT_SCHEMA.migrations[6].version, 7)
        self.assertEqual(VERSION_SIX_SCHEMA.version, 6)
        self.assertFalse(any(table.startswith("evaluation_") for table in self.active_tables))
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 6)
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT * FROM _optpilot_migrations ORDER BY version"
        )], self.migration_history)

    def test_duplicate_service_identity_rolls_back_the_sql_transaction(self):
        self._evaluation("eval-a")
        self._request("original", request_id="caller-id")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._request("temporary-step")
                self._request("conflicting", request_id="caller-id", method="open_system")
        rows = self.db.execute("SELECT journal_id,method FROM evaluation_requests").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("original", "score")])
        # Uniqueness rejects a duplicate insertion; semantic retry recovery is not implemented here.

    def test_service_scopes_and_adapter_global_identity_are_distinct(self):
        self._evaluation("eval-a")
        self._evaluation("eval-b")
        self._request("a", request_id="same-id")
        self._request("b", evaluation="eval-b", actor="eval-b:procedure", request_id="same-id")
        self._request("candidate-channel", channel="candidate_service", request_id="same-id")
        self._request("adapter-a", channel="adapter", scope_id="", request_id="adapter-id")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._request("adapter-b", evaluation="eval-b", actor="eval-b:procedure",
                              channel="adapter", scope_id="", request_id="adapter-id")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._request("adapter-with-local-scope", channel="adapter", scope_id="local-scope")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evaluation_requests").fetchone()[0], 4)

    def test_references_reject_missing_version_blob_and_actor_rows(self):
        self._evaluation("eval-a")
        self.db.commit()
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        invalid_updates = (
            ("UPDATE evaluation_runs SET evaluation_version=? WHERE id='eval-a'", "missing-version"),
            ("UPDATE evaluation_runs SET procedure_run_id=? WHERE id='eval-a'", "missing-actor"),
        )
        for statement, value in invalid_updates:
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                with self.db:
                    self.db.execute(statement, (value,))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._request("missing-blob", params_blob="missing-blob")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_managed_actor_can_precede_measurements_and_be_reused(self):
        self._evaluation("eval-a")
        actor = self._candidate("eval-a", "candidate-run")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)
        self._connection("eval-a", "connection")
        for identity in ("measurement-1", "measurement-2"):
            self._measurement("eval-a", identity, "candidate-run", "connection")
            self._assignment("assignment:" + identity, identity, actor)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(DISTINCT actor_run_id) FROM evaluation_control_assignments"
        ).fetchone()[0], 1)
        stored_actor = self.db.execute("SELECT admitted_at,measurement_id FROM evaluation_actors WHERE run_id=?",
                                       (actor,)).fetchone()
        self.assertEqual(tuple(stored_actor), (3, None))

    def test_two_evaluations_reference_one_system_and_evidence_record(self):
        for suffix in ("a", "b"):
            self._evaluation("eval-" + suffix)
            self._candidate("eval-" + suffix, "candidate-" + suffix)
            self._connection("eval-" + suffix, "connection-" + suffix)
        self._insert(
            "evaluation_message_streams", sender_id="stream", environment_version="v-environment",
            system_id="shared-system", registration_connection_id="connection-a", registered_at=3,
        )
        envelope = {
            "message_id": "message", "sender_id": "stream", "system_id": "shared-system",
            "sequence": 1, "system_time": 0, "payload": {"type": "event", "event": "reading", "data": 7},
        }
        self._insert(
            "evaluation_message_records", record_id="record", system_id="shared-system", position=1,
            wall_time=4, message_id="message", sender_id="stream", sequence=1,
            envelope_blob=self._blob(envelope), payload_type="event",
        )
        for suffix in ("a", "b"):
            self._measurement("eval-" + suffix, "measurement-" + suffix, "candidate-" + suffix,
                              "connection-" + suffix, records=["record"])
        self.db.commit()
        rows = self.db.execute(
            "SELECT m.evaluation_run_id,c.system_id,m.record_ids_json FROM evaluation_measurements m "
            "JOIN evaluation_connections c ON c.connection_id=m.connection_id ORDER BY m.evaluation_run_id"
        ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("eval-a", "shared-system", '["record"]'), ("eval-b", "shared-system", '["record"]'),
        ])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evaluation_message_records").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._insert(
                    "evaluation_message_records", record_id="duplicate", system_id="shared-system", position=2,
                    wall_time=5, message_id="message", sender_id="stream", sequence=2,
                    envelope_blob=self.params_blob, payload_type="event",
                )

    def test_method_return_storage_is_separate_from_current_call_state(self):
        self._evaluation("eval-a")
        actor = self._candidate("eval-a", "candidate-run")
        self._connection("eval-a", "connection")
        self._measurement("eval-a", "measurement", "candidate-run", "connection")
        self._assignment("assignment", "measurement", actor)
        accepted = {
            "call_id": "call", "status": "accepted", "uncertainty": False,
            "uncertain_about": [], "result_status": "pending",
        }
        terminal_return = encode({"outcome": "ok", "value": accepted})
        self._request("submit", channel="adapter", scope_id="", method="submit_call",
                      terminal_json=terminal_return, terminal_at=4)
        self._insert(
            "evaluation_calls", call_id="call", actor_run_id=actor, submission_id="submission",
            submission_blob=self.params_blob, submission_digest=request_digest({}), measurement_id="measurement",
            assignment_id="assignment", assignment_revision=1, operation="synthesize_and_measure",
            principal_json=encode({"role": "candidate", "run_id": actor, "participant": "participant",
                                   "binding": "recipe", "measurement_id": "measurement"}),
            state_json=encode(accepted), created_at=4, updated_at=4,
        )
        succeeded = {**accepted, "status": "succeeded", "result_status": "available", "result": None}
        self.db.execute("UPDATE evaluation_calls SET state_json=?,updated_at=5 WHERE call_id='call'",
                        (encode(succeeded),))
        self.assertEqual(self.db.execute(
            "SELECT terminal_json FROM evaluation_requests WHERE journal_id='submit'"
        ).fetchone()[0], terminal_return)
        self.assertEqual(json.loads(self.db.execute(
            "SELECT state_json FROM evaluation_calls WHERE call_id='call'"
        ).fetchone()[0]), succeeded)
        # This demonstrates separate storage, not an SQL/API guarantee against overwriting terminal_json.

    def test_backend_submissions_are_scoped_and_usage_identity_is_global(self):
        self._execution("execution-a", "backend-a", "submission")
        self._execution("execution-b", "backend-b", "submission")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._execution("execution-duplicate", "backend-a", "submission")
        usage = {"cost_id": "cost", "meter": "reagent_ml", "amount": 1, "record_ids": []}
        self._insert("evaluation_usage", cost_id="cost", usage_json=encode(usage),
                     content_digest=request_digest(usage), first_reporting_execution_id="execution-a", recorded_at=5)
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self._insert("evaluation_usage", cost_id="cost", usage_json=encode(usage),
                             content_digest=request_digest(usage), first_reporting_execution_id="execution-b", recorded_at=6)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evaluation_usage").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
