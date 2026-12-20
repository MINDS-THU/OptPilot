"""Read saved SimCraft events without starting a simulator or changing a ledger."""

import hashlib
import unittest
from unittest.mock import patch

import test_evaluation_results as results

from optpilot._evaluation_records import _CALLBACK_DEPLOYMENT
from optpilot._evaluation_results import trigger_report
from optpilot._evaluation_store import put_json, record_issue
from optpilot._experiment_store import database, encode, transaction
from optpilot.evaluation_simulation import evaluation_measurement_playback, evaluation_measurement_rerun_preview


class EvaluationSimulationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = results.EvaluationResultsTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.store = self.fixture.store
        self.run = self.fixture.run
        self.revision = trigger_report(self.store, self.run["id"], at=9)["revision"]
        with database(self.store) as db, transaction(db):
            for suffix in ("one", "two"):
                connection = "connection-" + suffix
                system = "system-" + suffix
                binding = {"provider_id": "provider-" + suffix, "deployment": {
                    "format": _CALLBACK_DEPLOYMENT, "environment_version": self.fixture.environment,
                    "program": {**self.fixture.function, "options_schema": True},
                    "interpreter": {"dependencies": {"simcraft-worlds": "0.2.0a1"}},
                }}
                db.execute("UPDATE evaluation_connections SET resolution_json=?,events_json=? WHERE connection_id=?",
                           (encode(binding), encode(["tick"]), connection))
                for sender in ("simulation-" + suffix, "foreign-" + suffix):
                    db.execute("""
                        INSERT INTO evaluation_message_streams
                        (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                        VALUES (?,?,?,?,3)
                    """, (sender, self.fixture.environment, system, connection))
                db.execute("""
                    INSERT INTO evaluation_callback_stream_connections(connection_id,sender_id,registered_at)
                    VALUES (?,?,3)
                """,
                           (connection, "simulation-" + suffix))

    def record(self, db, position, wall_time, *, system="one", stream="simulation", size=0, name="tick"):
        record = f"{system}-{position}"
        sender = f"{stream}-{system}"
        envelope = {
            "message_id": "message-" + record, "sender_id": sender, "system_id": "system-" + system,
            "sequence": position, "system_time": float(position),
            "payload": {"type": "event", "event": name, "data": {"value": position, "details": "x" * size}},
        }
        db.execute("""
            INSERT INTO evaluation_message_records
            (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
            VALUES (?,?,?,?,?,?,?,?,'event')
        """, (record, envelope["system_id"], position, wall_time, envelope["message_id"], sender, position,
              put_json(db, envelope)))

    def read(self, measurement_id="m1", *, revision=None):
        return evaluation_measurement_playback(self.store, self.run["evaluation"], self.run["id"],
                                               revision=self.revision if revision is None else revision,
                                               measurement_id=measurement_id)

    def test_only_the_selected_window_and_provider_are_exported_read_only(self):
        with database(self.store) as db, transaction(db):
            self.record(db, 2, 4)  # The start position is excluded.
            self.record(db, 3, 4)  # A distinct position may share the ingestion clock.
            self.record(db, 4, 6, stream="foreign")
            self.record(db, 5, 7)
            self.record(db, 6, 7)
            self.record(db, 5, 7, system="two")
        ledger = self.store / "experiments.sqlite3"
        digest = hashlib.sha256(ledger.read_bytes()).digest()
        with patch("subprocess.Popen", side_effect=AssertionError("must not start any process")):
            first, second = self.read(), self.read("m2")
        self.assertEqual([event["record_id"] for event in first["playback"]["events"]], ["one-3", "one-5"])
        self.assertEqual([event["record_id"] for event in second["playback"]["events"]], ["two-5"])
        self.assertEqual(first["playback"]["start"], results.boundary(2, 4))
        self.assertEqual(first["playback"]["end"], results.boundary(5, 7))
        self.assertEqual(first["playback"]["environment_version"], self.fixture.environment)
        self.assertNotIn("scene_environment_version", first["playback"])
        self.assertEqual(first["playback"]["events"][1]["data"]["value"], 5)
        self.assertEqual(hashlib.sha256(ledger.read_bytes()).digest(), digest)

    def test_only_the_exact_report_revision_authorizes_membership(self):
        self.fixture.measurement("later")
        later = trigger_report(self.store, self.run["id"], at=10)["revision"]
        with self.assertRaisesRegex(ValueError, "exactly one assignment"):
            self.read("later")
        with self.assertRaisesRegex(ValueError, "Unknown report revision"):
            self.read(revision=later + 1)
        self.assertEqual(self.read("later", revision=later), {"status": "unavailable", "reason": "no_events"})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET participant='q' WHERE measurement_id='m1'")
        with self.assertRaisesRegex(ValueError, "does not match the report assignment"):
            self.read()

    def test_reports_an_unavailable_window_and_refuses_oversize_evidence(self):
        self.assertEqual(self.read(), {"status": "unavailable", "reason": "no_events"})
        with database(self.store) as db, transaction(db):
            self.record(db, 5, 7, size=4096)
        with patch("optpilot.evaluation_simulation._MAX_BYTES", 1024):
            self.assertEqual(self.read(), {"status": "unavailable", "reason": "too_large"})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='failed' WHERE measurement_id='m1'")
        self.assertEqual(self.read(), {"status": "unavailable", "reason": "measurement_incomplete"})

    def test_recognizes_gaps_inside_its_window_on_the_same_callback_stream(self):
        with database(self.store) as db, transaction(db):
            self.record(db, 5, 7)
            self.record(db, 5, 7, system="two")
            record_issue(db, "poll_gap", {
                "connection_id": "connection-one", "events": ["tick"], "ingestion_boundary": results.boundary(2, 4),
            }, system_id="system-one")
        self.assertEqual(self.read()["status"], "available")
        with database(self.store) as db, transaction(db):
            record_issue(db, "poll_gap", {
                "connection_id": "connection-one", "events": ["tick"], "ingestion_boundary": results.boundary(2, 5),
            }, system_id="system-one")
        self.assertEqual(self.read(), {"status": "unavailable", "reason": "event_gap"})
        self.assertEqual(self.read("m2")["status"], "available")

    def test_a_scan_limit_never_returns_a_partial_window(self):
        with database(self.store) as db, transaction(db):
            self.record(db, 3, 5, name="other")
            self.record(db, 4, 6, name="other")
            self.record(db, 5, 7)
        with patch("optpilot.evaluation_simulation._MAX_EVENTS", 1):
            self.assertEqual(self.read(), {"status": "unavailable", "reason": "too_large"})
        self.assertEqual([event["record_id"] for event in self.read()["playback"]["events"]], ["one-5"])

    def test_non_simcraft_or_wrong_provider_is_never_read(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET resolution_json='{}' WHERE connection_id='connection-one'")
            db.execute("UPDATE evaluation_callback_stream_connections SET sender_id='simulation-one' WHERE connection_id='connection-two'")
        self.assertEqual(self.read(), {"status": "unavailable", "reason": "unsupported_environment"})
        with self.assertRaisesRegex(ValueError, "does not match the measurement"):
            self.read("m2")


    def test_rerun_preview_refuses_unsealed_reports_without_writes(self):
        ledger = self.store / "experiments.sqlite3"
        before = hashlib.sha256(ledger.read_bytes()).digest()
        args = (self.store, self.run["evaluation"], self.run["id"])
        with patch("subprocess.Popen", side_effect=AssertionError("must not start any process")):
            self.assertEqual(evaluation_measurement_rerun_preview(*args, revision=self.revision, measurement_id="m1"),
                             {"status": "unavailable", "reason": "source_run_unsealed"})
            with self.assertRaisesRegex(ValueError, "exactly one assignment"):
                evaluation_measurement_rerun_preview(*args, revision=self.revision, measurement_id="unrelated")
        self.assertEqual(hashlib.sha256(ledger.read_bytes()).digest(), before)
