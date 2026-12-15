"""Exact target requests through a real callback subprocess and Core receipts."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot._batch_coordinator import committed_callback_receipt
from optpilot._content_identity import request_digest
from optpilot._evaluation_advances import _exact_clock_poll, confirm_callback_advance
from optpilot._evaluation_records import (
    ingest_poll, read_connection, read_message_records, record_callback_sources,
    register_callback_message_stream, register_connection,
)
from optpilot._evaluation_requests import accept_request, lookup_request
from optpilot._experiment_store import database
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot._interaction_services import _advance_emitted_request
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation, read_evaluation


MODEL = """from optpilot._callback_adapter_host import main

class Model:
    def initialize(self, initial, emit):
        return {"now": 0.0, "advances": 0, "delivery": initial}

    def system_time(self, state):
        return state["now"]

    def advance(self, state, until, emit):
        raise AssertionError("This fixture requires exact system-clock advance.")

    def advance_exact(self, state, target, emit):
        while state["now"] < target:
            state["now"] += 1.0
            state["advances"] += 1
            delivery = state["delivery"]
            if delivery is None:
                emit({"type": "operation_requested", "operation": "load",
                      "request_id": "load-" + str(state["advances"]), "data": None})
            elif state["advances"] == 1:
                emit({"type": "event", "event": "transport_arrived", "data": {
                    **delivery, "arrival_id": delivery["native_id"] + ":arrival"}})
            elif state["advances"] == 2:
                emit({"type": "event", "event": "transport_stopped", "data": {
                    **delivery, "arrival_ids": [delivery["native_id"] + ":arrival"]}})
        return []

raise SystemExit(main(Model()))
"""

TRANSPORT_INITIAL = {
    "type": "object", "properties": {key: {"type": "string"} for key in ("job_id", "native_id")},
    "required": ["job_id", "native_id"], "additionalProperties": False,
}


def evidence_schema(identity, schema):
    return {**TRANSPORT_INITIAL, "properties": {**TRANSPORT_INITIAL["properties"], identity: schema},
            "required": [*TRANSPORT_INITIAL["required"], identity]}


TRANSPORT_EVENTS = {
    "transport_arrived": {"schema": evidence_schema("arrival_id", {"type": "string"})},
    "transport_stopped": {
        "schema": evidence_schema("arrival_message_ids", {"type": "array", "items": {"type": "string"}}),
        "source_references": [{
            "message_ids_field": "arrival_message_ids", "source_ids_field": "arrival_ids",
            "source_event": "transport_arrived", "identity_field": "arrival_id",
        }],
    },
}


@unittest.skipUnless(os.name == "posix", "Callback host requires inherited POSIX sockets")
class CallbackExactRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-exact-callback-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source_directory = self.root / "source"
        source_directory.mkdir()
        (source_directory / "adapter.py").write_text(MODEL)
        source = freeze_directory(self.store, source_directory)
        program = {"source": source, "command": ["python3", "adapter.py"],
                   "options_schema": {"type": "null"}}

        def save(kind, spec):
            return register_definition(self.store, {"$schema": DEFINITION_SCHEMA,
                "kind": kind, "spec": spec}, artifact_id="exact-runtime-" + kind.lower())["ref"]

        interface = save("EnvironmentInterface", {"operations": {"load": {
            "call_mode": "on_request", "arguments_schema": {"type": "null"},
            "result_schema": {"type": "null"}, "request_data_schema": {"type": "null"},
        }}, "events": TRANSPORT_EVENTS})
        self.environment = save("Environment", {"environment_interface": interface,
            "implementation": program, "mode": "create", "config": {}, "backends": {}})
        evaluation = save("Evaluation", {"instances": [], "participants": {}, "assignments": [],
            "procedure": program, "procedure_options": None,
            "environments": {"simulation": self.environment},
            "permissions": {"source": source, "command": ["python3", "adapter.py"]},
            "trials": {}, "budget": {"limits": []}, "report": {}})
        self.run = allocate_evaluation(self.store, evaluation, {"$schema": DEFINITION_SCHEMA,
            "kind": "RuntimeSettings", "spec": {"backends": {}, "participants": {}}})["id"]
        admit_evaluation(self.store, self.run, resolution={})
        self.deployment = {"fixture": "exact-target-request"}
        self.resolution = resolve_callback_host(self.store, self.environment, deployment=self.deployment,
            initialization_schema={"anyOf": [{"type": "null"}, TRANSPORT_INITIAL]})
        self.start_host()
        self.binding = {"provider_id": self.host.provider_id, "deployment": self.host.deployment,
                        "coordinator_id": "coordinator"}
        self.counter = 0

    def start_host(self):
        self.host = CallbackAdapterHost(self.store, self.environment, state_dir=self.root / "provider",
            deployment=self.deployment, resolution=self.resolution, coordinator_id="coordinator", startup_timeout=10)
        self.addCleanup(self.host.close)
        self.transport = self.host.attach()

    def dispatch(self, method, params, connection=None):
        self.counter += 1
        journal = accept_request(self.store, channel="adapter", scope_id="",
            request_id="exact-runtime-" + str(self.counter), method=method, params=params,
            evaluation_run_id=self.run, environment_version=self.environment, connection_id=connection)
        return self.transport.submit(journal["journal_id"], timeout=5).result(6)

    def test_request_at_exact_target_uses_original_authenticated_poll_receipt(self):
        self.assertIsNone(self.host.process.poll())
        self.assertNotEqual(self.host.process.pid, os.getpid())
        description = self.dispatch("describe", None)["terminal"]["value"]
        self.assertIn("exact_system_clock", description["extensions"])
        opened = self.dispatch("open", {"mode": "create", "config": {}, "initial": None, "events": []})
        connection = register_connection(self.store, open_journal_id=opened["journal_id"],
            adapter_description=description,
            resolution={key: self.binding[key] for key in ("provider_id", "deployment")})
        identity = connection["connection_id"]
        metadata = self.host.session_metadata(identity)
        register_callback_message_stream(self.store, connection_id=identity,
            sender_id=metadata["sender_id"], coordinator_id="coordinator")

        advance = self.dispatch("advance", {"connection_id": identity,
            "until": {"from_system_time": 0.0, "to_system_time": 1.0}}, identity)
        self.assertIsNone(advance["terminal"])
        self.assertEqual(advance["unconfirmed"]["error"]["code"], "advance_boundary_pending")
        with self.assertRaisesRegex(ValueError, "confirmed successful advance"):
            confirm_callback_advance(self.store, advance["journal_id"], **self.binding)

        polled = self.dispatch("poll", {"connection_id": identity, "after": None, "limit": 100}, identity)
        page = polled["terminal"]["value"]
        self.assertEqual(page["boundary"]["system_time"], 1.0)
        self.assertEqual(len(page["messages"]), 1)
        message = page["messages"][0]
        self.assertEqual(message["system_time"], 1.0)
        self.assertEqual(message["payload"], {"type": "operation_requested", "operation": "load",
                                             "request_id": "load-1", "data": None})
        ingestion = ingest_poll(self.store, poll_journal_id=polled["journal_id"], coordinator_id="coordinator")
        sources = self.host.source_metadata(identity, [message["message_id"]])
        record_callback_sources(self.store, polled["journal_id"], sources, coordinator_id="coordinator")
        receipt = committed_callback_receipt(self.store, polled["journal_id"], **self.binding)
        self.assertEqual(receipt["boundary"], ingestion["ingestion_boundary"])
        self.assertEqual(self.host.acknowledge(receipt), receipt)

        confirmed = self.transport.submit(advance["journal_id"], timeout=5).result(6)
        self.assertEqual(confirmed["terminal"], {"outcome": "ok", "value": {
            **ingestion["ingestion_boundary"], "system_time": 1.0}})
        wire = confirmed["progress"]["adapter_transport"]
        self.assertEqual(wire["binding"], {key: self.binding[key] for key in ("provider_id", "deployment")})
        self.assertEqual(wire["received"]["result_digest"], request_digest(confirmed["terminal"]))
        checkpoint = confirm_callback_advance(self.store, advance["journal_id"], **self.binding)
        self.assertEqual(checkpoint["poll_journal_id"], polled["journal_id"])
        self.assertEqual(checkpoint["boundary"], confirmed["terminal"]["value"])
        self.assertTrue(_advance_emitted_request(self.store, lookup_request(self.store, advance["journal_id"])))
        for field, value in (("provider_id", "foreign-provider"), ("deployment", {"model": "foreign"}),
                             ("coordinator_id", "foreign-coordinator")):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    confirm_callback_advance(self.store, advance["journal_id"], **{**self.binding, field: value})

        # A later empty collection cannot replace the original request-bearing
        # checkpoint, and retrying the same advance must not execute the model again.
        replayed = self.transport.submit(advance["journal_id"], timeout=5).result(6)
        self.assertEqual(replayed["terminal"], confirmed["terminal"])
        later = self.dispatch("poll", {"connection_id": identity, "after": page["cursor"], "limit": 100}, identity)
        self.assertEqual(later["terminal"]["value"]["messages"], [])
        ingest_poll(self.store, poll_journal_id=later["journal_id"], coordinator_id="coordinator")
        self.assertEqual(confirm_callback_advance(self.store, advance["journal_id"], **self.binding), checkpoint)
        records = read_message_records(self.store, connection["system_id"])
        self.assertEqual([row["message_id"] for row in records], [message["message_id"]])
        self.assertEqual([row["record_id"] for row in records], ingestion["record_ids"])

    def test_procedure_exact_service_yields_at_request_and_replays_without_advancing(self):
        description = self.dispatch("describe", None)["terminal"]["value"]
        opened = self.dispatch("open", {"mode": "create", "config": {}, "initial": None, "events": []})
        connection = register_connection(self.store, open_journal_id=opened["journal_id"],
            adapter_description=description,
            resolution={key: self.binding[key] for key in ("provider_id", "deployment")})
        identity = connection["connection_id"]
        metadata = self.host.session_metadata(identity)
        register_callback_message_stream(self.store, connection_id=identity,
            sender_id=metadata["sender_id"], coordinator_id="coordinator")
        coordinator = InteractionCoordinator(self.store, self.run, environment_version=self.environment,
            coordinator_id="coordinator", host=self.host, transport=self.transport,
            function_backend=None, candidates=None)
        services = InteractionProcedureServices(coordinator)
        procedure_id = read_evaluation(self.store, self.run)["procedure_run_id"]

        def service(identity, start, target):
            return accept_request(self.store, channel="service", scope_id=procedure_id,
                actor_run_id=procedure_id, request_id=identity, method="advance_system",
                params={"connection_id": connection["connection_id"], "until": {
                    "from_system_time": start, "to_system_time": target}}, evaluation_run_id=self.run)

        first = service("service-first", 0.0, 3.0)
        first_result = services.advance_system(self.store, first["journal_id"], first["params"])
        self.assertEqual(first_result["outcome"], "ok", first_result)
        self.assertEqual(first_result["value"]["system_time"], 3.0)
        first_progress = lookup_request(self.store, first["journal_id"])["progress"]["exact_advance"]
        self.assertTrue(first_progress["completed"])
        with database(self.store) as db:
            first_children = [row[0] for row in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE parent_journal_id=? AND method='advance' ORDER BY rowid",
                (first["journal_id"],))]
            proof = db.execute("""SELECT p.* FROM evaluation_callback_poll_proofs p
                JOIN evaluation_requests r ON r.connection_id=p.connection_id
                 AND json_extract(r.progress_json,'$.system_advance.poll_journal_id')=p.poll_journal_id
                WHERE r.journal_id=?""", (first_children[0],)).fetchone()
            self.assertIsNotNone(proof["provider_generation"])
            self.assertEqual(proof["end_offset"], 3)
            self.assertEqual(_exact_clock_poll(db, identity, first_result["value"], "coordinator"), first_result["value"])
        self.assertEqual(len(first_children), 1)
        self.assertTrue(_advance_emitted_request(self.store, lookup_request(self.store, first_children[0])))
        records_after_first = read_message_records(self.store, connection["system_id"])
        self.assertEqual([row["payload"]["request_id"] for row in records_after_first],
                         ["load-1", "load-2", "load-3"])

        replay = services.advance_system(self.store, first["journal_id"], first["params"])
        self.assertEqual(replay, first_result)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE parent_journal_id=? AND method='advance'",
                                        (first["journal_id"],)).fetchone()[0], 1)
        self.assertEqual(read_message_records(self.store, connection["system_id"]), records_after_first)

        second = service("service-second", 3.0, 5.0)
        second_result = services.advance_system(self.store, second["journal_id"], second["params"])
        self.assertEqual(second_result["outcome"], "ok", second_result)
        self.assertEqual(second_result["value"]["system_time"], 5.0)
        all_records = read_message_records(self.store, connection["system_id"])
        self.assertEqual([row["payload"]["request_id"] for row in all_records],
                         ["load-1", "load-2", "load-3", "load-4", "load-5"])
        self.assertEqual([row["system_time"] for row in all_records], [1.0, 2.0, 3.0, 4.0, 5.0])

    def test_fake_transport_stop_preserves_arrival_reference_across_provider_restart(self):
        delivery = {"job_id": "lab-delivery-1", "native_id": "fake-route-1"}
        description = self.dispatch("describe", None)["terminal"]["value"]
        opened = self.dispatch("open", {"mode": "create", "config": {}, "initial": delivery,
                                       "events": list(TRANSPORT_EVENTS)})
        self.assertEqual(opened["terminal"]["outcome"], "ok", opened)
        connection = register_connection(self.store, open_journal_id=opened["journal_id"],
            adapter_description=description,
            resolution={key: self.binding[key] for key in ("provider_id", "deployment")})
        identity, system = connection["connection_id"], connection["system_id"]

        def coordinator():
            return InteractionCoordinator(self.store, self.run, environment_version=self.environment,
                coordinator_id="coordinator", host=self.host, transport=self.transport,
                function_backend=None, candidates=None)

        def pending_advance(start, stop):
            request = self.dispatch("advance", {"connection_id": identity,
                "until": {"from_system_time": start, "to_system_time": stop}}, identity)
            self.assertIsNone(request["terminal"])
            self.assertEqual(request["unconfirmed"]["error"]["code"], "advance_boundary_pending")
            return request["journal_id"]

        arrival_advance = pending_advance(0, 1)
        arrival_cut = coordinator().poll(identity)
        arrival, = read_message_records(self.store, system)
        self.assertEqual(arrival["payload"], {"type": "event", "event": "transport_arrived",
                                             "data": {**delivery, "arrival_id": "fake-route-1:arrival"}})
        self.assertEqual((arrival_cut["position"], arrival["system_time"]), (arrival["position"], 1))
        self.assertEqual(self.transport.submit(arrival_advance, timeout=5).result(6)["terminal"]["value"],
                         {**arrival_cut, "system_time": 1})
        arrival_proof = confirm_callback_advance(self.store, arrival_advance, **self.binding)
        self.assertEqual(self.host.acknowledgement_status(identity)["end_offset"], 1)

        # The provider has saved the stop and the original advance, but that
        # advance cannot complete until Core commits the corresponding poll.
        stop_advance = pending_advance(1, 2)
        poll = self.dispatch("poll", {"connection_id": identity, "after": read_connection(
            self.store, identity)["poll_cursor"], "limit": 100}, identity)
        stop_envelope, = poll["terminal"]["value"]["messages"]
        self.assertEqual(read_message_records(self.store, system), [arrival])
        self.assertEqual(self.host.acknowledgement_status(identity)["end_offset"], 1)
        self.host.close()
        self.start_host()
        self.assertEqual(self.host.provider_id, self.binding["provider_id"])
        self.assertEqual(self.transport.submit(stop_advance, timeout=5).result(6)["unconfirmed"]["error"]["code"],
                         "advance_boundary_pending")
        restore = coordinator()
        stop_cut = restore.poll(identity)
        same_arrival, stopped = read_message_records(self.store, system)
        self.assertEqual(same_arrival, arrival)
        self.assertEqual(stopped["message_id"], stop_envelope["message_id"])
        self.assertEqual(stopped["payload"], {"type": "event", "event": "transport_stopped",
            "data": {**delivery, "arrival_message_ids": [arrival["message_id"]]}})
        self.assertEqual((stop_cut["position"], stopped["system_time"]), (stopped["position"], 2))
        self.assertEqual(self.transport.submit(stop_advance, timeout=5).result(6)["terminal"]["value"],
                         {**stop_cut, "system_time": 2})
        stop_proof = confirm_callback_advance(self.store, stop_advance, **self.binding)
        self.assertEqual(stop_proof["poll_journal_id"], poll["journal_id"])
        self.assertEqual(self.host.acknowledgement_status(identity)["end_offset"], 2)

        later = restore.poll(identity)
        self.assertEqual(later["position"], stop_cut["position"])
        self.assertEqual(read_message_records(self.store, system), [arrival, stopped])
        self.assertEqual(confirm_callback_advance(self.store, arrival_advance, **self.binding), arrival_proof)
        self.assertEqual(confirm_callback_advance(self.store, stop_advance, **self.binding), stop_proof)

    def test_compact_receipt_repairs_original_commit_and_lost_reply_before_new_poll(self):
        description = self.dispatch("describe", None)["terminal"]["value"]
        opened = self.dispatch("open", {"mode": "create", "config": {}, "initial": None, "events": []})
        connection = register_connection(self.store, open_journal_id=opened["journal_id"],
            adapter_description=description,
            resolution={key: self.binding[key] for key in ("provider_id", "deployment")})
        identity = connection["connection_id"]
        self.assertTrue(self.host.supports_acknowledge_v2)

        def coordinator():
            return InteractionCoordinator(self.store, self.run, environment_version=self.environment,
                coordinator_id="coordinator", host=self.host, transport=self.transport,
                function_backend=None, candidates=None)

        def proofs():
            with database(self.store) as db:
                return [dict(row) for row in db.execute("SELECT * FROM evaluation_callback_poll_proofs ORDER BY poll_order")]

        current = coordinator()
        with patch.object(self.host, "source_metadata", side_effect=TimeoutError("before source evidence")):
            with self.assertRaisesRegex(TimeoutError, "before source"):
                current.poll(identity)
        first, = proofs()
        self.assertIsNone(first["provider_generation"])
        self.assertIsNone(self.host.acknowledgement_status(identity))
        journal_id = first["poll_journal_id"]
        self.assertIn("record_ingestion", lookup_request(self.store, journal_id)["progress"])
        self.assertNotIn("callback_sources", lookup_request(self.store, journal_id)["progress"])

        real_acknowledge = self.host.acknowledge_v2
        acknowledgements = []

        def lose_reply(receipt):
            acknowledgements.append(real_acknowledge(receipt))
            raise TimeoutError("after provider commit")

        with patch.object(self.host, "acknowledge_v2", side_effect=lose_reply):
            with self.assertRaisesRegex(TimeoutError, "after provider"):
                coordinator().poll(identity)
        self.assertEqual(proofs(), [first])
        self.assertEqual(self.host.acknowledgement_status(identity), acknowledgements[0])

        coordinator().poll(identity)
        recovered, later = proofs()
        self.assertEqual(recovered, {**first, "provider_generation": acknowledgements[0]["generation"]})
        self.assertEqual(recovered["prefix_digest"], later["prefix_digest"])
        self.assertGreater(later["provider_generation"], recovered["provider_generation"])
        stale_status = acknowledgements[0]
        with patch.object(self.host, "acknowledgement_status", return_value=stale_status):
            with self.assertRaisesRegex(ValueError, "history differs"):
                coordinator().poll(identity)
        self.assertEqual(proofs(), [recovered, later])
