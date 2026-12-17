"""Atomic, shared-system evidence ingestion without running an Adapter."""

from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from optpilot._active_schemas import EVALUATION_CALLBACK_SOURCE_LOOKUP_SQL
from optpilot._content_identity import request_digest
from optpilot._evaluation_records import (
    EvidenceError, UnsupportedHistory, _append_local_message, close_connection, ingest_poll, read_connection,
    read_message_records, record_callback_sources, register_callback_message_stream, register_connection,
    register_message_stream, validate_message_envelope,
)
from optpilot._evaluation_requests import _accept_request, accept_request, lookup_request, reconcile_request
from optpilot._evaluation_sources import _senders
from optpilot._evaluation_system_requests import ingest_system_request, list_system_requests
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


def boundary(position=0, wall_time=1, system_time=10):
    return {"position": position, "wall_time": wall_time, "system_time": system_time}


def message(sequence=1, *, sender="sender", system="system", message_id=None, payload=None):
    return {"message_id": message_id or f"{sender}-{sequence}", "sender_id": sender, "system_id": system,
            "sequence": sequence, "system_time": None,
            "payload": payload or {"type": "event", "event": "sensor", "data": 7}}


class EvaluationRecordsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "store"
        code = self.root / "code"
        code.mkdir()
        (code / "declared.txt").write_text("Never executed.")
        self.source = freeze_directory(self.store, code)
        self.program = {"source": self.source, "command": ["never-run"], "options_schema": {"type": "null"}}
        interface = document("EnvironmentInterface", {
            "operations": {"work": {"call_mode": "both", "arguments_schema": {"type": "integer"},
                                    "result_schema": {"type": "integer"}, "request_data_schema": {"type": "integer"},
                                    "progress_schema": {"type": "integer"}}},
            "events": {"sensor": {"schema": {"type": "integer"}}},
        })
        self.interface = register_definition(self.store, interface, artifact_id="interface")["ref"]
        self.environment = self.save_environment("environment")
        self.evaluation = self.save_evaluation("evaluation", self.environment)
        self.run = self.launch("run", self.evaluation)
        self.description = {"configuration_schema": {"type": "null"}, "initialization_schema": {"type": "null"},
                            "control_schema": {"type": "null"}, "open_modes": ["create", "connect"],
                            "cancel_call": False, "extensions": {}}
        self.counter = 0

    def save_environment(self, name, *, config=None, mode="connect", interface=None):
        return register_definition(self.store, document("Environment", {
            "environment_interface": interface or self.interface, "implementation": self.program,
            "mode": mode, "config": config, "backends": {},
        }), artifact_id=name)["ref"]

    def save_evaluation(self, name, environment):
        return register_definition(self.store, document("Evaluation", {
            "instances": [], "participants": {}, "assignments": [], "procedure": self.program,
            "procedure_options": None, "environments": {"lab": environment},
            "permissions": {"source": self.source, "command": ["never-run"]}, "trials": {},
            "budget": {"limits": []}, "report": {},
        }), artifact_id=name)["ref"]

    def launch(self, run_id, evaluation):
        runtime = document("RuntimeSettings", {"backends": {}, "participants": {}})
        allocate_evaluation(self.store, evaluation, runtime, run_id=run_id, at=1)
        admit_evaluation(self.store, run_id, resolution={}, at=2)
        return run_id

    def request(self, method, params, value, *, connection=None, run=None, environment=None, at=3):
        self.counter += 1
        result = accept_request(self.store, channel="adapter", scope_id="", request_id=f"request-{self.counter}",
                                method=method, params=params, evaluation_run_id=run or self.run,
                                environment_version=environment or self.environment, connection_id=connection, at=at)
        reconcile_request(self.store, result["journal_id"], {"outcome": "ok", "value": value}, at=at + 0.1)
        return result["journal_id"]

    def mark_callback_wire(self, journal_id, binding):
        journal = lookup_request(self.store, journal_id)
        marker = {"adapter_transport": {"binding": binding,
                  "received": {"result_digest": request_digest(journal["terminal"]), "received_at": journal["terminal_at"]}}}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(marker), journal_id))

    def open(self, connection="connection", *, system="system", coordinator="coordinator", position=0,
             run=None, environment=None, description=None, config=None, initial=None, mode="connect"):
        journal = self.request("open", {"mode": mode, "config": config, "initial": initial, "events": ["sensor"]},
                               {"system_id": system, "connection_id": connection, "coordinator_id": coordinator,
                                "clock_mode": "external", "boundary": boundary(position)},
                               run=run, environment=environment)
        result = register_connection(self.store, open_journal_id=journal,
                                     adapter_description=description or self.description, resolution={}, at=4)
        return journal, result

    def stream(self, sender="sender", connection="connection"):
        return register_message_stream(self.store, connection_id=connection, sender_id=sender,
                                       coordinator_id="coordinator", at=5)

    def poll(self, messages, *, connection="connection", after=None, cursor=None, position=0, gap=False,
             run=None, environment=None, at=6, reported=None):
        return self.request("poll", {"connection_id": connection, "after": after, "limit": 100},
                            {"messages": messages, "cursor": cursor or f"cursor-{self.counter}", "gap": gap,
                             "boundary": reported or boundary(position)}, connection=connection,
                            run=run, environment=environment, at=at)

    def ingest(self, journal, at=7):
        return ingest_poll(self.store, poll_journal_id=journal, coordinator_id="coordinator", received_at=at)

    def issues(self):
        with database(self.store) as db:
            return [{**dict(row), "evidence": read_json(db, row["evidence_blob"])} for row in
                    db.execute("SELECT * FROM evaluation_evidence_issues ORDER BY rowid")]

    def records(self, system="system"):
        return read_message_records(self.store, system)

    def append_local(self, envelope, *, at=7, coordinator="coordinator"):
        with database(self.store) as db, transaction(db):
            return _append_local_message(db, "connection", envelope, coordinator_id=coordinator, at=at)

    def test_local_intent_and_request_roll_back_as_one_transaction(self):
        self.open()
        self.stream("core")
        envelope = message(sender="core", payload={"type": "call", "call_id": "call-1",
                                                   "operation": "work", "arguments": 0})

        def save(db):
            record = _append_local_message(db, "connection", envelope, coordinator_id="coordinator", at=7)
            request, conflict = _accept_request(
                db, channel="adapter", scope_id="", request_id="submit-1", method="submit_call",
                params={"connection_id": "connection", "message": envelope},
                connection_id="connection", environment_version=self.environment, at=7,
            )
            self.assertIsNone(conflict)
            return record, request

        with self.assertRaisesRegex(RuntimeError, "before commit"):
            with database(self.store) as db, transaction(db):
                save(db)
                raise RuntimeError("Injected crash before commit")
        self.assertEqual(self.records(), [])
        with database(self.store) as db, transaction(db):
            self.assertIsNone(db.execute("SELECT 1 FROM evaluation_requests WHERE request_id='submit-1'").fetchone())
            self.assertEqual(db.execute("SELECT last_position FROM evaluation_systems").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT last_processed_sequence FROM evaluation_message_streams").fetchone()[0], 0)
            record, request = save(db)
        self.assertEqual(record["position"], 1)
        self.assertEqual(lookup_request(self.store, request["journal_id"])["params"]["message"], envelope)
        self.assertEqual(self.append_local(envelope, at=20), record)
        self.assertIsNone(read_connection(self.store, "connection")["poll_cursor"])

    def test_adapter_echo_of_local_intent_preserves_shared_record_order(self):
        self.open()
        self.stream("core")
        self.stream("adapter")
        envelope = message(sender="core", payload={"type": "call", "call_id": "call-1",
                                                   "operation": "work", "arguments": 0})
        original = self.append_local(envelope)
        receipt = self.ingest(self.poll([envelope, message(sender="adapter")], position=2), at=9)
        self.assertEqual(receipt["record_ids"][0], original["record_id"])
        self.assertEqual(self.records()[0], original)
        self.assertEqual([(r["sender_id"], r["position"]) for r in self.records()], [("core", 1), ("adapter", 2)])
        later = self.append_local(message(2, sender="core"), at=10)
        self.assertEqual(later["position"], 3)

    def test_local_exact_retry_survives_connection_close(self):
        self.open()
        self.stream("core")
        original = self.append_local(message(sender="core"))
        close = self.request("close", {"connection_id": "connection", "action": "disconnect"},
                             {"disconnected": True, "terminated": False}, connection="connection", at=8)
        close_connection(self.store, close_journal_id=close, coordinator_id="coordinator", at=9)
        self.assertEqual(self.append_local(message(sender="core"), at=10), original)
        with self.assertRaisesRegex(ValueError, "closed connection"):
            self.append_local(message(2, sender="core"), at=10)
        self.assertEqual(self.records(), [original])

    def test_local_changed_identity_sequence_or_coordinator_cannot_append(self):
        self.open()
        self.stream("core")
        original = self.append_local(message(sender="core"))
        changed = message(sender="core", payload={"type": "event", "event": "sensor", "data": 8})
        for envelope in (changed, message(sender="core", message_id="other"), message(3, sender="core")):
            with self.subTest(envelope=envelope), self.assertRaises(IdentityConflict):
                self.append_local(envelope)
        with self.assertRaises(IdentityConflict):
            self.append_local(message(2, sender="core"), coordinator="intruder")
        self.assertEqual(self.records(), [original])

    def test_local_invalid_business_value_and_registration_time_do_not_consume_sequence(self):
        self.open()
        self.stream("core")
        invalid = message(sender="core", payload={"type": "call", "call_id": "call-1",
                                                  "operation": "work", "arguments": "bad"})
        with self.assertRaisesRegex(ValueError, "EnvironmentInterface"):
            self.append_local(invalid)
        with self.assertRaisesRegex(ValueError, "precede"):
            self.append_local(message(sender="core"), at=4)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.append_local(message(sender="core"))["sequence"], 1)

    def test_new_local_or_poll_record_cannot_rewind_available_system_clock(self):
        self.open()
        self.stream("core")
        self.stream("adapter")
        original = self.append_local(message(sender="core"), at=20)
        with self.assertRaisesRegex(ValueError, "recorded system boundary"):
            self.append_local(message(2, sender="core"), at=19)
        poll = self.poll([message(sender="adapter")], position=2)
        with self.assertRaisesRegex(EvidenceError, "recorded system boundary"):
            self.ingest(poll, at=19)
        self.assertEqual(self.records(), [original])
        self.assertIsNone(read_connection(self.store, "connection")["poll_cursor"])
        # Old envelopes and old request receipts keep their original times.
        receipt = self.ingest(poll, at=21)
        self.assertEqual(self.ingest(poll, at=19), receipt)
        self.assertEqual(self.append_local(message(sender="core"), at=19), original)

    def test_replay_retains_first_record_identity_position_and_wall_time(self):
        self.open()
        self.stream()
        first = self.poll([message()], cursor="one", position=1)
        receipt = self.ingest(first, at=10)
        record = self.records()[0]
        second = self.poll([message(), message(2)], after="one", cursor="two", position=2)
        newer = self.ingest(second, at=20)
        self.assertEqual(receipt["record_ids"][0], newer["record_ids"][0])
        self.assertEqual(self.records()[0], record)
        self.assertEqual(record["wall_time"], 10)
        self.assertIsNone(record["system_time"])
        self.assertEqual(self.ingest(first, at=30), receipt)
        self.assertEqual(read_connection(self.store, "connection")["poll_cursor"], "two")
        self.assertEqual([r["position"] for r in self.records()], [1, 2])

    def test_shared_system_across_evaluations_uses_single_records_and_counter(self):
        self.open()
        original = self.stream()
        other_run = self.launch("other-run", self.evaluation)
        self.open("other", run=other_run)
        same = self.stream(connection="other")
        self.assertEqual(original, same)
        a = self.ingest(self.poll([message()], cursor="a", position=1))
        b = self.ingest(self.poll([message()], connection="other", cursor="b", position=1, run=other_run))
        self.assertEqual(a["record_ids"], b["record_ids"])
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(read_connection(self.store, "other")["evaluation_run_id"], other_run)

    def test_callback_streams_retain_environment_ownership_and_native_sources(self):
        create = self.save_environment("callback-create", mode="create")
        connect = self.save_environment("callback-connect", config={"system_id": "system"})
        create_run = self.launch("callback-creator", self.save_evaluation("creator", create))
        connect_run = self.launch("callback-peer", self.save_evaluation("peer", connect))
        binding = {"provider_id": "provider", "deployment": {
            "format": "optpilot.callback-adapter-host.v1", "environment_version": create}}
        description = {**self.description, "configuration_schema": True}

        def open_session(connection, mode, env, run, *, system="system", position=0, provider=binding, mark=True):
            journal = self.request("open", {"mode": mode, "config": {"system_id": system} if mode == "connect" else None,
                                            "initial": None, "events": ["sensor"]},
                {"system_id": system, "connection_id": connection, "coordinator_id": "coordinator",
                 "clock_mode": "external", "boundary": boundary(position)}, run=run, environment=env)
            if mark:
                self.mark_callback_wire(journal, provider)
            return register_connection(self.store, open_journal_id=journal, adapter_description=description,
                                       resolution=provider, at=4)

        def poll_page(connection, env, run, messages, cursor, *, after=None, at=6, provider=binding, mark=True):
            journal = self.poll(messages, connection=connection, run=run, environment=env, after=after, cursor=cursor, at=at)
            if mark:
                self.mark_callback_wire(journal, provider)
            return journal

        def stream(connection, sender="sender"):
            return register_callback_message_stream(self.store, connection_id=connection, sender_id=sender,
                                                    coordinator_id="coordinator", at=5)

        with self.assertRaises(UnsupportedHistory):
            open_session("unknown-history", "connect", connect, connect_run)
        open_session("creator", "create", create, create_run)
        with self.assertRaises(UnsupportedHistory):
            open_session("future-position", "connect", connect, connect_run, position=1)
        foreign = {**binding, "provider_id": "foreign"}
        with self.assertRaises(IdentityConflict):
            open_session("false-provider", "connect", connect, connect_run, provider=foreign)
        with self.assertRaises(IdentityConflict):
            open_session("no-wire-receipt", "connect", connect, connect_run, mark=False)
        open_session("peer", "connect", connect, connect_run)
        # A peer can recover before creator stream registration; each stream
        # retains the Environment of its actual collection connection.
        original = stream("peer")
        self.assertEqual(original["registration_connection_id"], "peer")
        self.assertEqual(original["environment_version"], connect)
        with self.assertRaises(IdentityConflict):
            stream("creator")
        self.assertEqual(stream("creator", "creator-sender")["environment_version"], create)
        with self.assertRaises(IdentityConflict):
            stream("peer", "replacement")

        envelope = message(payload={"type": "operation_requested", "operation": "work", "request_id": "r1", "data": 1})
        creator_envelope = message(sender="creator-sender", payload={**envelope["payload"], "request_id": "native-r1"})
        first = poll_page("peer", connect, connect_run, [envelope], "callback:provider:peer:1")
        second = poll_page("creator", create, create_run, [creator_envelope], "callback:provider:creator:1")
        first_result = self.ingest(first)
        second_result = self.ingest(second, at=8)
        self.assertNotEqual(first_result["record_ids"], second_result["record_ids"])
        source = {"source_id": "source-1", "model_connection_id": "creator", "system_time": None,
                  "payload": creator_envelope["payload"]}
        metadata = {"provider_id": "provider", "connection_id": "peer", "system_id": "system",
                    "messages": [{"message_id": envelope["message_id"], "source": source}]}
        saved_sources = record_callback_sources(self.store, first, metadata, coordinator_id="coordinator")
        self.assertEqual(saved_sources["record_ids"], first_result["record_ids"])
        self.assertEqual(record_callback_sources(self.store, first, metadata, coordinator_id="coordinator"), saved_sources)
        changed = deepcopy(metadata)
        changed["messages"][0]["source"]["source_id"] = "different"
        with self.assertRaises(IdentityConflict):
            record_callback_sources(self.store, first, changed, coordinator_id="coordinator")
        record = self.records()[0]
        self.assertEqual(record["record_id"], first_result["record_ids"][0])
        self.assertEqual(record["wall_time"], 7)
        self.assertEqual(self.ingest(first, at=9), first_result)
        routed = ingest_system_request(self.store, record["record_id"], coordinator_id="coordinator", at=9)
        self.assertEqual(list_system_requests(self.store, "peer", evaluation_run_id=connect_run), [routed])
        self.assertEqual(list_system_requests(self.store, "creator", evaluation_run_id=create_run), [])
        ingest_system_request(self.store, second_result["record_ids"][0], coordinator_id="coordinator", at=9)
        self.assertEqual([row["request_id"] for row in list_system_requests(self.store, "creator")], ["native-r1"])
        with database(self.store) as db:
            peer = read_connection(self.store, "peer")
            self.assertEqual(_senders(db, peer, ["sender"])["sender"]["environment_version"], connect)
            with self.assertRaises(ValueError):
                _senders(db, peer, ["creator-sender"])
        for cursor, provider, mark in (("callback:provider:creator:2", binding, True),
                                       ("callback:provider:peer:2", foreign, True),
                                       ("callback:provider:peer:2", binding, False)):
            with self.subTest(cursor=cursor, provider=provider, mark=mark):
                invalid = poll_page("peer", connect, connect_run, [message(2)], cursor, after="callback:provider:peer:1",
                                    at=10, provider=provider, mark=mark)
                with self.assertRaises(EvidenceError if cursor.endswith("creator:2") else IdentityConflict):
                    self.ingest(invalid, at=11)
        retained = self.records()
        self.assertEqual(len(retained), 2)
        self.assertEqual(read_connection(self.store, "peer")["poll_cursor"], "callback:provider:peer:1")

        self.stream("core", "creator")
        call = message(sender="core", payload={"type": "call", "call_id": "call-1", "operation": "work", "arguments": 0})
        with database(self.store) as db, transaction(db):
            local = _append_local_message(db, "creator", call, coordinator_id="coordinator", at=12)
        after = "callback:provider:peer:1"
        next_cursor = "callback:provider:peer:2"
        missing_intent = poll_page("peer", connect, connect_run, [call], next_cursor, after=after, at=13)
        with self.assertRaises(IdentityConflict):
            self.ingest(missing_intent, at=14)
        with database(self.store) as db, transaction(db):
            journal, conflict = _accept_request(db, channel="adapter", scope_id="", request_id="call:call-1:submit",
                method="submit_call", params={"connection_id": "creator", "message": call},
                evaluation_run_id=create_run, connection_id="creator", environment_version=create, at=12)
            self.assertIsNone(conflict)
            receipt = {"call_submission": {"call_id": "call-1", "adapter_journal_id": journal["journal_id"],
                                          "record_id": local["record_id"]}}
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(receipt), journal["journal_id"]))
        substituted = {**call, "payload": {**call["payload"], "arguments": 1}}
        bad_echo = poll_page("peer", connect, connect_run, [substituted], next_cursor, after=after, at=15)
        with self.assertRaises(IdentityConflict):
            self.ingest(bad_echo, at=16)
        echo = poll_page("peer", connect, connect_run, [call], next_cursor, after=after, at=17)
        with self.assertRaises(IdentityConflict):
            self.ingest(echo, at=18)
        own_echo = poll_page("creator", create, create_run, [call], "callback:provider:creator:2",
                             after="callback:provider:creator:1", at=19)
        self.assertEqual(self.ingest(own_echo, at=20)["record_ids"], [local["record_id"]])
        self.assertEqual(self.records(), [*retained, local])
        with database(self.store) as db, self.assertRaisesRegex(ValueError, "Environment and system"):
            _senders(db, peer, ["core"])

    def test_callback_source_references_require_exact_prior_recipient_stream_history(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1" / "source-references" / "interface.json"
        interface = register_definition(self.store, document("EnvironmentInterface", json.loads(fixture.read_text())),
                                        artifact_id="source-reference-interface")["ref"]
        create = self.save_environment("source-reference-create", mode="create", interface=interface)
        connect = self.save_environment("source-reference-connect", config={"system_id": "system"}, interface=interface)
        create_run = self.launch("source-reference-creator", self.save_evaluation("source-reference-creator", create))
        peer_run = self.launch("source-reference-peer", self.save_evaluation("source-reference-peer", connect))
        binding = {"provider_id": "source-reference-provider", "deployment": {
            "format": "optpilot.callback-adapter-host.v1", "environment_version": create}}
        events = ["vehicle_arrived", "cargo_loaded"]
        description = {**self.description, "configuration_schema": True}

        def open_callback(connection_id, mode, environment, run):
            config = None if mode == "create" else {"system_id": "system"}
            journal = self.request("open", {"mode": mode, "config": config, "initial": None, "events": events},
                {"system_id": "system", "connection_id": connection_id, "coordinator_id": "coordinator",
                 "clock_mode": "external", "boundary": boundary(0)}, run=run, environment=environment, at=3)
            self.mark_callback_wire(journal, binding)
            register_connection(self.store, open_journal_id=journal, adapter_description=description,
                                resolution=binding, at=4)
            sender = connection_id + "-sender"
            register_callback_message_stream(self.store, connection_id=connection_id, sender_id=sender,
                                             coordinator_id="coordinator", at=5)
            return sender

        creator_sender = open_callback("source-creator", "create", create, create_run)
        peer_sender = open_callback("source-peer", "connect", connect, peer_run)

        def source_event(source_id, arrival_id, vehicle="V1"):
            return {"source_id": source_id, "model_connection_id": "source-creator", "system_time": None,
                    "payload": {"type": "event", "event": "vehicle_arrived",
                                "data": {"arrival_id": arrival_id, "vehicle": vehicle}}}

        def retain_page(connection_id, run, environment, sender, envelope, cursor, after=None, reference=None, at=6):
            journal = self.poll([envelope], connection=connection_id, after=after, cursor=cursor,
                                run=run, environment=environment, at=at)
            self.mark_callback_wire(journal, binding)
            receipt = self.ingest(journal, at=at + 1)
            metadata = {"provider_id": binding["provider_id"], "connection_id": connection_id,
                        "system_id": "system", "messages": [{"message_id": envelope["message_id"],
                                                                  "source": reference}]}
            saved = record_callback_sources(self.store, journal, metadata, coordinator_id="coordinator")
            self.assertEqual(saved["record_ids"], receipt["record_ids"])
            return journal, metadata, saved

        arrivals, legacy_sources = {}, []
        for connection_id, run, environment, sender in (
                ("source-creator", create_run, create, creator_sender),
                ("source-peer", peer_run, connect, peer_sender)):
            envelope = message(sender=sender, payload={"type": "event", "event": "vehicle_arrived",
                "data": {"arrival_id": "arrival-1", "vehicle": "V1"}})
            legacy_sources.append(retain_page(connection_id, run, environment, sender, envelope,
                f"callback:{binding['provider_id']}:{connection_id}:1",
                reference=source_event("native-arrival", "arrival-1")))
            arrivals[connection_id] = envelope

        # Rebuild the projections using the migration's saved-receipt backfill.
        # Later native references must resolve against this migrated history.
        with database(self.store) as db:
            db.executescript("""BEGIN IMMEDIATE;
                DROP TABLE evaluation_callback_source_event_ids;
                DROP TABLE evaluation_callback_source_associations;
                DROP TABLE evaluation_callback_source_originals;
                """ + EVALUATION_CALLBACK_SOURCE_LOOKUP_SQL + "COMMIT;")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_callback_source_originals").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_callback_source_event_ids").fetchone()[0], 2)
        for journal, metadata, saved in legacy_sources:
            self.assertEqual(record_callback_sources(self.store, journal, metadata, coordinator_id="coordinator"), saved)

        arrival_peer_current_poll = message(2, sender=peer_sender, payload={"type": "event", "event": "vehicle_arrived",
            "data": {"arrival_id": "arrival-2", "vehicle": "V2"}})
        cargo_peer = message(3, sender=peer_sender, payload={"type": "event", "event": "cargo_loaded",
            "data": {"cargo": "C1", "arrival_message_ids": [arrivals["source-peer"]["message_id"],
                                                                  arrival_peer_current_poll["message_id"]]}})
        peer_source = {"source_id": "native-cargo", "model_connection_id": "source-creator", "system_time": None,
            "payload": {"type": "event", "event": "cargo_loaded", "data": {"cargo": "C1", "arrival_ids": ["arrival-1", "arrival-2"]}},
            "resolved_references": [{"message_ids_field": "arrival_message_ids", "source_ids_field": "arrival_ids",
                "source_event": "vehicle_arrived", "identity_field": "arrival_id", "source_ids": ["arrival-1", "arrival-2"],
                "message_ids": [arrivals["source-peer"]["message_id"], arrival_peer_current_poll["message_id"]]}]}
        peer_journal = self.poll([arrival_peer_current_poll, cargo_peer], connection="source-peer",
                                 after=f"callback:{binding['provider_id']}:source-peer:1",
                                 cursor=f"callback:{binding['provider_id']}:source-peer:3", run=peer_run,
                                 environment=connect, at=8)
        self.mark_callback_wire(peer_journal, binding)
        peer_receipt = self.ingest(peer_journal, at=9)
        peer_metadata = {"provider_id": binding["provider_id"], "connection_id": "source-peer", "system_id": "system",
                         "messages": [{"message_id": arrival_peer_current_poll["message_id"],
                                       "source": source_event("native-arrival-2", "arrival-2", "V2")},
                                      {"message_id": cargo_peer["message_id"], "source": peer_source}]}
        variants = []
        fabricated = deepcopy(peer_metadata)
        fabricated["messages"][1]["source"]["resolved_references"][0]["message_ids"][0] = "fabricated-message"
        variants.append(fabricated)
        cross_stream = deepcopy(peer_metadata)
        cross_stream["messages"][1]["source"]["resolved_references"][0]["message_ids"][0] = arrivals["source-creator"]["message_id"]
        variants.append(cross_stream)
        altered_ids = deepcopy(peer_metadata)
        altered_ids["messages"][1]["source"]["resolved_references"][0]["source_ids"] = ["other-arrival"]
        variants.append(altered_ids)
        future = deepcopy(peer_metadata)
        future["messages"][1]["source"]["resolved_references"][0]["message_ids"][1] = cargo_peer["message_id"]
        variants.append(future)
        wrong_connection = deepcopy(peer_metadata)
        wrong_connection["connection_id"] = "source-creator"
        variants.append(wrong_connection)
        for changed in variants:
            with self.subTest(metadata=changed), self.assertRaises(IdentityConflict):
                record_callback_sources(self.store, peer_journal, changed, coordinator_id="coordinator")
        peer_saved = record_callback_sources(self.store, peer_journal, peer_metadata, coordinator_id="coordinator")
        self.assertEqual(peer_saved["record_ids"], peer_receipt["record_ids"])
        self.assertEqual(record_callback_sources(self.store, peer_journal, peer_metadata,
                                                coordinator_id="coordinator"), peer_saved)

        creator_arrival_source = source_event("native-arrival-2", "arrival-2", "V2")
        arrival_creator_second = message(2, sender=creator_sender, payload=creator_arrival_source["payload"])
        retain_page("source-creator", create_run, create, creator_sender, arrival_creator_second,
            f"callback:{binding['provider_id']}:source-creator:2", after=f"callback:{binding['provider_id']}:source-creator:1",
            reference=creator_arrival_source, at=10)
        cargo_creator = message(3, sender=creator_sender, payload={"type": "event", "event": "cargo_loaded",
            "data": {"cargo": "C1", "arrival_message_ids": [arrivals["source-creator"]["message_id"],
                                                            arrival_creator_second["message_id"]]}})
        creator_source = deepcopy(peer_source)
        creator_source["resolved_references"][0]["message_ids"] = cargo_creator["payload"]["data"]["arrival_message_ids"]
        _, _, creator_saved = retain_page("source-creator", create_run, create, creator_sender, cargo_creator,
            f"callback:{binding['provider_id']}:source-creator:3", after=f"callback:{binding['provider_id']}:source-creator:2",
            reference=creator_source, at=12)
        self.assertNotEqual(peer_source["resolved_references"][0]["message_ids"],
                            creator_source["resolved_references"][0]["message_ids"])
        self.assertEqual(peer_saved["metadata"]["messages"][1]["source"], peer_source)
        self.assertEqual(creator_saved["metadata"]["messages"][0]["source"], creator_source)

    def test_mixed_stream_order_and_identical_business_data_remain_distinct(self):
        self.open()
        self.stream("one")
        self.stream("two")
        self.ingest(self.poll([message(sender="two"), message(sender="one"), message(2, sender="two")], position=3))
        self.assertEqual([(r["sender_id"], r["sequence"], r["position"]) for r in self.records()],
                         [("two", 1, 1), ("one", 1, 2), ("two", 2, 3)])

    def test_delayed_reported_boundary_never_rewinds_counter_or_claims_fresh_clock(self):
        self.open()
        self.stream()
        delayed = self.poll([message()], cursor="old", reported=boundary(0, 3, 9))
        self.open("other")
        self.stream("other-sender", "other")
        self.ingest(self.poll([message(sender="other-sender")], connection="other", position=1), at=10)
        receipt = self.ingest(delayed, at=20)
        self.assertEqual(receipt["reported_boundary"], boundary(0, 3, 9))
        self.assertEqual(receipt["ingestion_boundary"], boundary(2, 20, None))
        with database(self.store) as db:
            row = db.execute("SELECT * FROM evaluation_systems").fetchone()
            self.assertEqual(row["last_position"], 2)
            self.assertEqual(json.loads(row["boundary_json"]), boundary(2, 20, None))
        _, opened = self.open("third", position=1)
        self.assertEqual(opened["session"]["boundary"]["position"], 1)
        self.assertEqual(len(self.records()), 2)

    def test_unknown_nonzero_external_history_is_explicitly_unsupported(self):
        with self.assertRaisesRegex(UnsupportedHistory, "external history/catch-up") as error:
            self.open(position=9)
        self.assertEqual(self.issues()[0]["issue_id"], error.exception.issue_id)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_systems").fetchone()[0], 0)
        self.open()
        self.stream()
        journal = self.poll([message()], position=9)
        with self.assertRaises(UnsupportedHistory):
            self.ingest(journal)
        self.assertEqual(self.records(), [])
        self.assertIsNone(read_connection(self.store, "connection")["poll_cursor"])

    def test_coordinator_conflict_commits_issue_and_preserves_original_binding(self):
        self.open()
        with self.assertRaises(IdentityConflict) as error:
            self.open("other", coordinator="intruder")
        self.assertIn(error.exception.issue_id, [issue["issue_id"] for issue in self.issues()])
        with self.assertRaises(IdentityConflict):
            register_message_stream(self.store, connection_id="connection", sender_id="x", coordinator_id="intruder")
        self.stream()
        journal = self.poll([message()], position=1)
        with self.assertRaises(IdentityConflict):
            ingest_poll(self.store, poll_journal_id=journal, coordinator_id="intruder")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.ingest(journal)["ingestion_boundary"]["position"], 1)

    def test_stream_cannot_be_rebound_by_claimed_message_or_registration(self):
        self.open()
        stream = self.stream()
        self.open("other", system="different-system")
        with self.assertRaises(IdentityConflict):
            self.stream(connection="other")
        with self.assertRaises(IdentityConflict):
            self.ingest(self.poll([message(system="different-system")]))
        self.assertEqual(self.records(), [])
        self.assertEqual(self.stream(), stream)
        with self.assertRaisesRegex(EvidenceError, "Unregistered sender"):
            self.ingest(self.poll([message(sender="unknown")]))

    def test_same_system_other_environment_cannot_reuse_stream(self):
        self.open()
        self.stream()
        environment = self.save_environment("other-env", config={})
        evaluation = self.save_evaluation("other-eval", environment)
        run = self.launch("other-run", evaluation)
        description = deepcopy(self.description)
        description["configuration_schema"] = {"type": "object"}
        self.open("other", run=run, environment=environment, config={}, description=description)
        with self.assertRaises(IdentityConflict):
            self.stream(connection="other")
        with self.assertRaises(IdentityConflict):
            self.ingest(self.poll([message()], connection="other", run=run, environment=environment))
        self.assertEqual(self.records(), [])

    def test_message_and_sequence_conflicts_rollback_entire_batch_and_commit_issue(self):
        self.open()
        self.stream()
        self.ingest(self.poll([message()], cursor="one", position=1))
        original = self.records()
        changed = message()
        changed["payload"]["data"] = 8
        for bad in (changed, message(message_id="different-identity")):
            with self.subTest(bad=bad):
                journal = self.poll([message(2), bad], after="one", cursor="bad", position=2)
                with self.assertRaises(IdentityConflict) as error:
                    self.ingest(journal)
                self.assertEqual(self.issues()[-1]["issue_id"], error.exception.issue_id)
                self.assertEqual(self.records(), original)
                self.assertEqual(read_connection(self.store, "connection")["poll_cursor"], "one")
                self.assertNotIn("record_ingestion", lookup_request(self.store, journal)["progress"])
        self.ingest(self.poll([message(2)], after="one", position=2))
        self.assertEqual([r["position"] for r in self.records()], [1, 2])

    def test_message_id_is_global_across_systems(self):
        self.open()
        self.stream()
        self.ingest(self.poll([message()], position=1))
        self.open("other", system="other-system")
        self.stream("other-sender", "other")
        collision = message(sender="other-sender", system="other-system", message_id="sender-1")
        with self.assertRaises(IdentityConflict):
            self.ingest(self.poll([collision], connection="other", position=1))
        self.assertEqual(self.records("other-system"), [])

    def test_explicit_gap_records_endpoints_and_unknown_control_completeness(self):
        self.open()
        self.stream()
        with self.assertRaisesRegex(EvidenceError, "Unexplained forward sequence jump"):
            self.ingest(self.poll([message(3)]))
        receipt = self.ingest(self.poll([message(3)], gap=True, position=1))
        issue = next(issue["evidence"] for issue in self.issues() if issue["issue_id"] in receipt["issue_ids"])
        self.assertEqual(issue["discontinuities"], [{"sender_id": "sender", "previous_sequence": 0, "observed_sequence": 3}])
        self.assertEqual(issue["control_completeness"], "unknown")
        self.assertNotIn("missing_range", issue)
        self.assertEqual([record["sequence"] for record in self.records()], [3])
        cursor = receipt["cursor"]
        with self.assertRaises(IdentityConflict):
            self.ingest(self.poll([message(2)], after=cursor, gap=True))
        no_messages = self.ingest(self.poll([], after=cursor, gap=True))
        self.assertEqual(len(no_messages["issue_ids"]), 1)

    def test_cursor_stale_poll_rejected_without_partial_writes(self):
        self.open()
        self.stream()
        one = self.poll([message()], cursor="one", position=1)
        stale = self.poll([message(2)], cursor="two", position=2)
        self.ingest(one)
        with self.assertRaisesRegex(IdentityConflict, "committed connection cursor"):
            self.ingest(stale)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(read_connection(self.store, "connection")["poll_cursor"], "one")

    def test_database_failure_rolls_back_records_sequences_cursor_and_receipt(self):
        self.open()
        self.stream()
        journal = self.poll([message()], position=1)
        with database(self.store) as db, transaction(db):
            db.execute("""CREATE TRIGGER fail_cursor BEFORE UPDATE OF poll_cursor ON evaluation_connections
                          BEGIN SELECT RAISE(ABORT, 'injected cursor failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ingest(journal)
        self.assertEqual(self.records(), [])
        self.assertIsNone(read_connection(self.store, "connection")["poll_cursor"])
        self.assertNotIn("record_ingestion", lookup_request(self.store, journal)["progress"])
        with database(self.store) as db, transaction(db):
            self.assertEqual(db.execute("SELECT last_processed_sequence FROM evaluation_message_streams").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_cursor")
        self.assertEqual(self.ingest(journal)["ingestion_boundary"]["position"], 1)

    def test_malformed_body_rolls_back_batch_but_original_journal_survives(self):
        self.open()
        self.stream()
        invalid = message(2, payload={"type": "call_result", "call_id": "call"})
        journal = self.poll([message(), invalid])
        with self.assertRaisesRegex(EvidenceError, "missing fields") as error:
            self.ingest(journal)
        self.assertEqual(self.records(), [])
        self.assertEqual(lookup_request(self.store, journal)["terminal"]["value"]["messages"][1], invalid)
        self.assertEqual(self.issues()[0]["issue_id"], error.exception.issue_id)
        self.assertEqual(self.issues()[0]["evidence"]["poll_journal_id"], journal)

    def test_all_body_variants_and_invalid_structural_values(self):
        snapshot = {"call_id": "call", "status": "succeeded", "uncertainty": False, "uncertain_about": [],
                    "result_status": "available", "result": 9}
        bodies = [
            {"type": "operation_requested", "operation": "work", "request_id": "r", "data": 1},
            {"type": "call", "operation": "work", "call_id": "call", "arguments": 2, "request_id": "r"},
            {"type": "call_status", "snapshot": snapshot},
            {"type": "call_progress", "call_id": "call", "data": 3},
            {"type": "call_result", "call_id": "call", "result": 4},
            {"type": "event", "event": "sensor", "data": 5, "call_id": "call"},
            {"type": "request_closed", "request_id": "r", "reason": "answered"},
        ]
        self.open()
        self.stream()
        receipt = self.ingest(self.poll([message(i, payload=body) for i, body in enumerate(bodies, 1)], position=7))
        self.assertEqual(receipt["issue_ids"], [])
        self.assertEqual([r["payload"]["type"] for r in self.records()], [body["type"] for body in bodies])
        bad_bodies = [
            {"type": "unknown"}, {"type": "event", "event": "sensor", "data": 1, "invented": 2},
            {"type": "request_closed", "request_id": "r", "reason": "unknown"},
            {"type": "call_status", "snapshot": {**snapshot, "uncertainty": True}},
            {"type": "call_status", "snapshot": {**snapshot, "result_status": "pending"}},
            {"type": "call_status", "snapshot": {**snapshot, "status": "failed"}},
            {"type": "call_status", "snapshot": {**snapshot, "error": {"code": "made-up", "message": "", "details": None}}},
        ]
        for body in bad_bodies:
            with self.subTest(body=body), self.assertRaises(ValueError):
                validate_message_envelope(message(payload=body))
        for patch_ in ({"sequence": True}, {"sequence": 0}, {"system_time": float("nan")},
                       {"message_id": None}, {"payload": []}):
            with self.subTest(patch=patch_), self.assertRaises(ValueError):
                validate_message_envelope({**message(), **patch_})

    def test_business_schema_errors_preserve_raw_evidence_and_unknown_calls(self):
        self.open()
        self.stream()
        bodies = [
            {"type": "call", "operation": "work", "call_id": "known", "arguments": "invalid"},
            {"type": "call_result", "call_id": "known", "result": "invalid"},
            {"type": "call_result", "call_id": "unknown", "result": {"opaque": True}},
            {"type": "event", "event": "sensor", "data": "invalid"},
        ]
        receipt = self.ingest(self.poll([message(i, payload=body) for i, body in enumerate(bodies, 1)], position=4))
        self.assertEqual([r["payload"] for r in self.records()], bodies)
        self.assertEqual(len(receipt["issue_ids"]), 4)
        self.assertEqual([issue["kind"] for issue in self.issues()],
                         ["business_schema", "business_schema", "unresolved_call", "business_schema"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 0)

    def test_open_retry_binding_and_description_validation(self):
        journal, original = self.open()
        self.assertEqual(register_connection(self.store, open_journal_id=journal, adapter_description=self.description,
                                             resolution={}, at=99), original)
        with self.assertRaises(IdentityConflict):
            register_connection(self.store, open_journal_id=journal, adapter_description=self.description,
                                resolution={"changed": True}, at=99)
        with self.assertRaises(IdentityConflict):
            self.open()  # A new open cannot reuse the same connection identity.
        bad = deepcopy(self.description)
        bad["initialization_schema"] = {"type": "invalid-type"}
        with self.assertRaisesRegex(EvidenceError, "invalid JSON Schema"):
            self.open("bad", description=bad)
        with self.assertRaisesRegex(EvidenceError, "mode/config"):
            self.open("bad-config", config={})
        self.assertEqual(read_connection(self.store, "connection"), original)

    def test_adapter_schema_missing_dependency_never_downloads(self):
        description = deepcopy(self.description)
        description["configuration_schema"] = {"$ref": "https://invalid.test/never-download"}
        with patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            with self.assertRaisesRegex(EvidenceError, "missing JSON Schema dependency"):
                self.open(description=description)

    def test_new_create_cannot_claim_an_existing_system_but_original_retry_recovers(self):
        environment = self.save_environment("creator", mode="create")
        evaluation = self.save_evaluation("creation-evaluation", environment)
        run = self.launch("creation-run", evaluation)
        journal, saved = self.open("created", environment=environment, run=run, mode="create")
        self.assertEqual(register_connection(self.store, open_journal_id=journal, adapter_description=self.description,
                                             resolution={}, at=20), saved)
        with self.assertRaisesRegex(IdentityConflict, "new independent system_id"):
            self.open("another-create", environment=environment, run=run, mode="create")
        self.open("another-create", system="independent", environment=environment, run=run, mode="create")
        # A connection can subsequently share the created system.
        self.open("connected", system="system")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_systems").fetchone()[0], 2)

    def test_business_schema_dependencies_and_recursion_become_issues_without_erasing_records(self):
        interface = document("EnvironmentInterface", {"operations": {}, "events": {
            "sensor": {"schema": {"$ref": "https://invalid.test/never-download"}},
            "recursive": {"schema": {"$ref": "#"}}, "": {"schema": True},
        }})
        reference = register_definition(self.store, interface, artifact_id="external-interface")["ref"]
        environment = self.save_environment("external-environment", interface=reference)
        evaluation = self.save_evaluation("external-evaluation", environment)
        run = self.launch("external-run", evaluation)
        self.open(environment=environment, run=run)
        self.stream()
        messages = [message(), message(2, payload={"type": "event", "event": "recursive", "data": None}),
                    message(3, payload={"type": "event", "event": "", "data": None})]
        with patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            receipt = self.ingest(self.poll(messages, position=3, environment=environment, run=run))
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(len(receipt["issue_ids"]), 2)
        self.assertIn("missing JSON Schema dependency", self.issues()[0]["evidence"]["message"])
        self.assertIn("cannot evaluate JSON Schema", self.issues()[1]["evidence"]["message"])

    def test_wire_integer_outside_local_storage_capacity_is_explicitly_unsupported(self):
        self.open()
        self.stream()
        envelope = message(2**63)
        self.assertEqual(validate_message_envelope(envelope), envelope)
        journal = self.poll([envelope], gap=True)
        with self.assertRaisesRegex(UnsupportedHistory, "SQLite integer range") as error:
            self.ingest(journal)
        self.assertEqual(self.issues()[-1]["issue_id"], error.exception.issue_id)
        self.assertEqual(self.records(), [])

    def test_close_retry_false_results_and_reopen_need_new_identity(self):
        self.open()
        self.stream()
        delayed = self.poll([message()], at=6, position=1)
        close = self.request("close", {"connection_id": "connection", "action": "disconnect"},
                             {"disconnected": False, "terminated": False}, connection="connection", at=8)
        result = close_connection(self.store, close_journal_id=close, coordinator_id="coordinator", at=9)
        self.assertIsNone(result["disconnected_at"])
        close = self.request("close", {"connection_id": "connection", "action": "disconnect"},
                             {"disconnected": True, "terminated": False}, connection="connection", at=10)
        result = close_connection(self.store, close_journal_id=close, coordinator_id="coordinator", at=11)
        self.assertEqual(result["disconnected_at"], 11)
        self.assertIsNone(result["termination_confirmed_at"])
        self.assertEqual(close_connection(self.store, close_journal_id=close, coordinator_id="coordinator", at=99), result)
        self.ingest(delayed, at=12)  # Previously accepted evidence may arrive after close.
        cursor = read_connection(self.store, "connection")["poll_cursor"]
        later = self.poll([message(2)], after=cursor, at=13)
        with self.assertRaisesRegex(EvidenceError, "after this connection was disconnected"):
            self.ingest(later, at=14)
        with self.assertRaises(IdentityConflict):
            self.open()
        self.open("reopened", position=1)
        self.stream(connection="reopened")
        self.ingest(self.poll([message(), message(2)], connection="reopened", position=2, at=15), at=16)
        self.assertEqual(len(self.records()), 2)

    def test_boundary_and_received_clocks_are_finite_and_do_not_replace_message_clock(self):
        self.open()
        self.stream()
        for clock in (True, "12", float("inf")):
            journal = self.poll([])
            with self.subTest(clock=clock), self.assertRaises(ValueError):
                self.ingest(journal, at=clock)
        malformed = self.poll([], reported=boundary(wall_time=None))
        with self.assertRaisesRegex(EvidenceError, "finite number"):
            self.ingest(malformed)
        malformed = self.poll([], reported=boundary(position=True))
        with self.assertRaises(EvidenceError):
            self.ingest(malformed)
        receipt = self.ingest(self.poll([message()], reported=boundary(1, 1, None)), at=15)
        self.assertIsNone(self.records()[0]["system_time"])
        self.assertEqual(receipt["ingestion_boundary"]["wall_time"], 15)


if __name__ == "__main__":
    unittest.main()
