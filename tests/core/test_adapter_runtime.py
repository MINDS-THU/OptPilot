"""Journal-before-bytes, correlated replies and real SDK process recovery."""

from concurrent.futures import ThreadPoolExecutor
import base64
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import test_evaluation_requests as requests_fixture
from optpilot.adapter_runtime import AdapterMethod, AdapterRuntime, received_receipt
from optpilot._evaluation_records import ingest_poll, register_connection
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._experiment_store import database, transaction
from optpilot.sdk.protocol import decode_json, encode_json


DESCRIPTION = {"configuration_schema": True, "initialization_schema": {"type": "null"},
               "control_schema": True, "open_modes": ["connect"], "cancel_call": False, "extensions": {}}
SESSION = {"system_id": "system", "connection_id": "connection", "coordinator_id": "coordinator",
           "clock_mode": "external", "boundary": {"position": 0, "wall_time": 10, "system_time": None}}
DEPLOYMENT = {"implementation": "fixed-fixture-v1", "runtime": "python-fixture"}


PROCESS = r'''
import json, os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from optpilot.sdk import RequestJournal, Method, serve
from optpilot.sdk.protocol import error_result
root, mode = Path(sys.argv[1]), sys.argv[2]
journal = RequestJournal(root / "provider.sqlite3", provider_id="provider", binding={"implementation":"fixed-fixture-v1"})
session = {"system_id":"system", "connection_id":"connection", "coordinator_id":"coordinator",
           "clock_mode":"external", "boundary":{"position":0,"wall_time":10,"system_time":None}}
def log(name):
    with (root / (name + ".log")).open("a") as stream:
        stream.write("once\n"); stream.flush(); os.fsync(stream.fileno())
def prepare(request):
    return {"native_id": request["id"]}
def execute(request, intent):
    log("execute")
    with sqlite3.connect(root / "native.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS effects (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO effects VALUES (?)", (intent["native_id"],))
    if mode == "crash_after_effect": os._exit(71)
    return {"outcome":"ok", "value":session}
def reconcile(request, intent):
    log("reconcile")
    with sqlite3.connect(root / "native.sqlite3") as db:
        row = db.execute("SELECT id FROM effects WHERE id=?", (intent["native_id"],)).fetchone()
    return {"outcome":"ok", "value":session} if row else error_result("unconfirmed","unknown","")
class DropReply:
    def write(self, data): os._exit(72)
    def flush(self): pass
method = Method.action(revision="v1",params_schema=True,value_schema=True,
                       prepare=prepare,execute=execute,reconcile=reconcile)
raise SystemExit(serve(journal,{"open":method},stdout=DropReply() if mode == "drop_reply" else None))
'''


@unittest.skipUnless(os.name == "posix", "Adapter transport requires POSIX descriptors")
class AdapterRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = requests_fixture.EvaluationRequestsTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store, self.root, self.environment = self.fixture.store, self.fixture.root, self.fixture.environment
        self.methods = {name: AdapterMethod(True, True) for name in ("describe", "open", "poll", "extension", "close")}

    def request(self, identity="request", method="describe", params=None, **kwargs):
        return accept_request(self.store, channel="adapter", scope_id="", request_id=identity, method=method,
                              params=params, environment_version=self.environment, **kwargs)

    def transport(self, **kwargs):
        local, peer = socket.socketpair()
        writer = os.fdopen(os.dup(local.fileno()), "wb", buffering=0)
        reader = os.fdopen(os.dup(local.fileno()), "rb", buffering=0)
        local.close()
        peer_reader, peer_writer = peer.makefile("rb"), peer.makefile("wb", buffering=0)
        runtime = AdapterRuntime(self.store, environment_version=self.environment, provider_id=kwargs.pop("provider_id", "provider"),
            deployment=kwargs.pop("deployment", DEPLOYMENT), methods=kwargs.pop("methods", self.methods), writer=writer, reader=reader, **kwargs)
        self.addCleanup(peer.close)
        self.addCleanup(peer_writer.close)
        self.addCleanup(peer_reader.close)
        self.addCleanup(runtime.close)
        return runtime, peer_reader, peer_writer

    def reply(self, writer, identity, value=DESCRIPTION, **fields):
        writer.write(encode_json({"id": identity, "outcome": "ok", "value": value, **fields}) + b"\n")

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Timed out waiting for asynchronous transport evidence")
            time.sleep(0.01)

    def issues(self):
        with database(self.store) as db:
            return [(row["kind"], read_json(db, row["evidence_blob"])) for row in db.execute(
                "SELECT kind,evidence_blob FROM evaluation_evidence_issues ORDER BY rowid")]

    def open_connection(self, runtime, reader, writer):
        opened = self.request("open", "open", {"mode": "connect", "config": None, "initial": None, "events": []},
                              evaluation_run_id="evaluation-one")
        pending = runtime.submit(opened["journal_id"])
        self.assertEqual(decode_json(reader.readline())["id"], "open")
        self.reply(writer, "open", SESSION)
        pending.result(3)
        return register_connection(self.store, open_journal_id=opened["journal_id"], adapter_description=DESCRIPTION,
                                   resolution={})

    def test_ended_activity_fences_fresh_effects_before_transport_bytes(self):
        runtime, reader, writer = self.transport()
        request = self.request("late-open", "open", {"mode": "connect", "config": None, "initial": None, "events": []},
                               evaluation_run_id="evaluation-one")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET activity_ended_at=20 WHERE id='evaluation-one'")
        with self.assertRaisesRegex(ValueError, "activity has ended"):
            runtime.submit(request["journal_id"])
        self.assertNotIn("adapter_transport", lookup_request(self.store, request["journal_id"])["progress"])
        self.assertEqual(select.select([reader], [], [], 0)[0], [])

    def test_existing_open_replay_and_fresh_cleanup_survive_activity_end(self):
        runtime, reader, writer = self.transport()
        connection = self.open_connection(runtime, reader, writer)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET activity_ended_at=20 WHERE id='evaluation-one'")
        replay = runtime.submit(connection["open_journal_id"]).result(3)
        self.assertEqual(replay["terminal"]["value"], SESSION)
        cleanup = self.request("cleanup", "close", {"connection_id": "connection", "action": "disconnect"},
                               connection_id="connection", evaluation_run_id="evaluation-one")
        future = runtime.submit(cleanup["journal_id"])
        self.assertEqual(decode_json(reader.readline())["id"], "cleanup")
        self.reply(writer, "cleanup", {"disconnected": True, "terminated": False})
        self.assertEqual(future.result(3)["terminal"]["outcome"], "ok")

    def test_original_request_and_contract_commit_before_first_byte(self):
        request = self.request()
        runtime, reader, writer = self.transport()
        write = os.write
        observed = []

        def checked_write(descriptor, data):
            saved = lookup_request(self.store, request["journal_id"])
            observed.append(saved["progress"]["adapter_transport"]["binding"])
            return write(descriptor, data)

        with patch("optpilot.adapter_runtime.os.write", side_effect=checked_write):
            future = runtime.submit(request["journal_id"])
            wire = decode_json(reader.readline())
        self.assertEqual(observed, [runtime.binding])
        saved = lookup_request(self.store, request["journal_id"])
        self.assertEqual(wire, {"id": "request", "method": "describe", "params": None})
        self.assertEqual(saved["progress"]["adapter_transport"]["binding"]["deployment"], DEPLOYMENT)
        self.reply(writer, "request")
        result = future.result(3)
        self.assertEqual(result["terminal"]["value"], DESCRIPTION)
        receipt = received_receipt(self.store, request["journal_id"])
        self.assertEqual(receipt["received_at"], result["terminal_at"])
        self.assertNotIn("record_ingestion", result["progress"])
        self.assertEqual(runtime.submit(request["journal_id"]).result(), result)
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def test_concurrent_out_of_order_ids_and_exact_inflight_attach(self):
        requests = [self.request(str(index)) for index in range(8)]
        runtime, reader, writer = self.transport()
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = list(pool.map(lambda row: runtime.submit(row["journal_id"]), requests))
        self.assertIs(runtime.submit(requests[0]["journal_id"]), futures[0])
        identities = [decode_json(reader.readline())["id"] for _ in requests]
        for identity in reversed(identities):
            self.reply(writer, identity, {**DESCRIPTION, "cancel_call": int(identity) % 2 == 0})
        for index, future in enumerate(futures):
            self.assertEqual(future.result(3)["terminal"]["value"]["cancel_call"], index % 2 == 0)
        self.assertEqual(runtime.pending_count, 0)

    def test_timeout_does_not_close_unrelated_request_and_late_reply_is_adopted(self):
        first, second = self.request("slow"), self.request("fast")
        runtime, reader, writer = self.transport()
        slow = runtime.submit(first["journal_id"], timeout=0.05)
        fast = runtime.submit(second["journal_id"], timeout=3)
        self.assertEqual({decode_json(reader.readline())["id"] for _ in range(2)}, {"slow", "fast"})
        self.assertEqual(slow.result(2)["unconfirmed"]["error"]["code"], "transport_timeout")
        self.assertEqual(runtime.pending_count, 1)
        self.reply(writer, "fast")
        self.assertEqual(fast.result(2)["terminal"]["outcome"], "ok")
        self.reply(writer, "slow")
        self.wait_for(lambda: lookup_request(self.store, first["journal_id"])["terminal"] is not None)
        self.assertEqual(runtime.pending_count, 0)
        self.assertIsNotNone(received_receipt(self.store, first["journal_id"]))
        self.assertEqual(runtime.submit(first["journal_id"]).result()["terminal"]["outcome"], "ok")
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def test_unknown_id_and_conflicting_duplicate_are_durable_without_poisoning(self):
        request = self.request()
        runtime, reader, writer = self.transport()
        future = runtime.submit(request["journal_id"])
        reader.readline()
        self.reply(writer, "alien")
        self.reply(writer, "request")
        original = future.result(3)
        self.reply(writer, "request", {**DESCRIPTION, "cancel_call": True})
        self.wait_for(lambda: len(self.issues()) == 2)
        self.assertEqual(lookup_request(self.store, request["journal_id"])["terminal"], original["terminal"])
        self.assertEqual([kind for kind, _ in self.issues()], ["adapter_transport_protocol", "identity_conflict"])

    def test_unconfirmed_wire_value_survives_local_timeout_and_later_reconciles(self):
        request = self.request()
        runtime, reader, writer = self.transport()
        first = runtime.submit(request["journal_id"])
        reader.readline()
        result = {"outcome": "unconfirmed", "value": DESCRIPTION,
                  "error": {"code": "adapter.reconciling", "message": "", "details": None}}
        writer.write(encode_json({"id": "request", **result}) + b"\n")
        observed = first.result(3)
        receipt = received_receipt(self.store, request["journal_id"])
        self.assertEqual(receipt["result"], result)
        retry = runtime.submit(request["journal_id"], timeout=0.05)
        self.assertEqual(decode_json(reader.readline())["id"], "request")
        self.assertEqual(retry.result(2)["unconfirmed"], observed["unconfirmed"])
        self.assertEqual(received_receipt(self.store, request["journal_id"]), receipt)
        self.reply(writer, "request")
        self.wait_for(lambda: lookup_request(self.store, request["journal_id"])["terminal"] is not None)
        self.assertEqual(received_receipt(self.store, request["journal_id"])["result"]["outcome"], "ok")

    def test_wire_receipt_does_not_publish_positions_or_supply_first_ingestion_time(self):
        runtime, reader, writer = self.transport()
        self.open_connection(runtime, reader, writer)
        request = self.request("poll", "poll", {"connection_id": "connection", "after": None, "limit": 1},
                               connection_id="connection")
        pending = runtime.submit(request["journal_id"])
        reader.readline()
        self.reply(writer, "poll", {"messages": [], "cursor": "one", "gap": False,
                                     "boundary": {"position": 0, "wall_time": 10, "system_time": 20}})
        result = pending.result(3)
        wire = received_receipt(self.store, request["journal_id"])
        self.assertNotIn("record_ingestion", result["progress"])
        receipt = ingest_poll(self.store, poll_journal_id=request["journal_id"], coordinator_id="coordinator",
                              received_at=wire["received_at"] + 20)
        self.assertEqual(receipt["ingestion_boundary"]["wall_time"], wire["received_at"] + 20)
        self.assertIsNone(receipt["ingestion_boundary"]["system_time"])
        self.assertEqual(ingest_poll(self.store, poll_journal_id=request["journal_id"], coordinator_id="coordinator",
                                    received_at=wire["received_at"] + 30), receipt)

    def test_extension_null_and_zero_returns_are_preserved(self):
        runtime, reader, writer = self.transport()
        self.open_connection(runtime, reader, writer)
        for index, value in enumerate((None, 0)):
            request = self.request(str(index), "extension", {"connection_id": "connection", "name": "snapshot", "arguments": value},
                                   connection_id="connection")
            pending = runtime.submit(request["journal_id"])
            self.assertEqual(decode_json(reader.readline())["params"]["arguments"], value)
            self.reply(writer, str(index), value)
            saved = pending.result(3)
            self.assertIn("value", saved["terminal"])
            self.assertEqual(saved["terminal"]["value"], value)

    def test_malformed_result_and_optional_value_are_not_adopted(self):
        runtime, reader, writer = self.transport()
        for index, reply in enumerate((
            {"outcome": "ok", "value": None},
            {"outcome": "ok", "value": DESCRIPTION, "extra": True},
            {"outcome": "failed", "value": {"not": "description"},
             "error": {"code": "provider.known", "message": "", "details": None}},
        )):
            request = self.request(str(index))
            future = runtime.submit(request["journal_id"])
            reader.readline()
            writer.write(encode_json({"id": str(index), **reply}) + b"\n")
            result = future.result(3)
            self.assertIsNone(result["terminal"])
            self.assertEqual(result["unconfirmed"]["error"]["code"], "transport_protocol")
            self.assertIsNone(received_receipt(self.store, request["journal_id"]))
        self.assertEqual(len(self.issues()), 3)

    def test_oversized_and_duplicate_key_frames_are_bounded_evidence(self):
        for identity, raw in (("large", b"x" * 1025),
                              ("duplicate", b'{"id":"duplicate","id":"other","outcome":"ok","value":null}\n')):
            runtime, reader, writer = self.transport(max_line_bytes=512, max_evidence_bytes=32)
            request = self.request(identity)
            pending = runtime.submit(request["journal_id"])
            reader.readline()
            writer.write(raw)
            result = pending.result(3)
            self.assertIsNone(result["terminal"])
            kind, evidence = self.issues()[-1]
            self.assertEqual(kind, "adapter_transport_protocol")
            self.assertLessEqual(len(base64.b64decode(evidence["prefix_base64"])), 32)
            runtime.close()

    def test_fixed_method_schema_and_connection_provider_binding_are_enforced(self):
        runtime, reader, writer = self.transport()
        self.open_connection(runtime, reader, writer)
        request = self.request("inspect-extension", "extension", {"connection_id": "connection", "name": "snapshot", "arguments": 3},
                              connection_id="connection")
        changed, _, _ = self.transport(methods={"extension": AdapterMethod({"properties": {"arguments": {"type": "string"}}}, True)})
        with self.assertRaises(ValueError):
            changed.submit(request["journal_id"])
        changed, _, _ = self.transport(provider_id="wrong-provider")
        with self.assertRaises(IdentityConflict):
            changed.submit(request["journal_id"])
        self.assertIsNone(lookup_request(self.store, request["journal_id"])["terminal"])
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def test_connection_without_transport_binding_cannot_be_silently_adopted(self):
        opened = self.request("legacy-open", "open", {"mode": "connect", "config": None, "initial": None, "events": []},
                              evaluation_run_id="evaluation-one")
        reconcile_request(self.store, opened["journal_id"], {"outcome": "ok", "value": SESSION})
        register_connection(self.store, open_journal_id=opened["journal_id"], adapter_description=DESCRIPTION, resolution={})
        request = self.request("extension", "extension", {"connection_id": "connection", "name": "snapshot", "arguments": None},
                               connection_id="connection")
        runtime, reader, _ = self.transport()
        with self.assertRaisesRegex(ValueError, "implicit adoption"):
            runtime.submit(request["journal_id"])
        with self.assertRaisesRegex(ValueError, "retroactive provider adoption"):
            runtime.submit(opened["journal_id"])
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def test_open_cannot_override_fixed_environment_before_effect(self):
        request = self.request("wrong-config", "open", {"mode": "connect", "config": {"new": "implementation"},
                                                       "initial": None, "events": []})
        runtime, reader, _ = self.transport()
        with self.assertRaisesRegex(ValueError, "selected fixed Environment"):
            runtime.submit(request["journal_id"])
        self.assertNotIn("adapter_transport", lookup_request(self.store, request["journal_id"])["progress"])
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def test_launch_metadata_is_detached_and_reply_schema_is_enforced(self):
        deployment = dict(DEPLOYMENT)
        schema = {"properties": {"cancel_call": {"const": False}}}
        runtime, reader, writer = self.transport(deployment=deployment, methods={"describe": AdapterMethod(True, schema)})
        deployment["implementation"] = "mutated"
        schema["properties"]["cancel_call"] = True
        runtime.binding["provider_id"] = "mutated"
        self.assertEqual(runtime.binding, {"provider_id": "provider", "deployment": DEPLOYMENT})
        request = self.request()
        future = runtime.submit(request["journal_id"])
        reader.readline()
        self.reply(writer, "request", {**DESCRIPTION, "cancel_call": True})
        self.assertIsNone(future.result(3)["terminal"])

    def test_changed_contract_cannot_recover_original_request(self):
        request = self.request()
        first, reader, _ = self.transport()
        pending = first.submit(request["journal_id"])
        reader.readline()
        first.close()
        self.assertEqual(pending.result(2)["unconfirmed"]["outcome"], "unconfirmed")
        other, _, _ = self.transport(methods={"describe": AdapterMethod(True, True, revision="changed")})
        with self.assertRaises(IdentityConflict):
            other.submit(request["journal_id"])
        self.assertEqual(self.issues()[-1][0], "adapter_transport_identity_conflict")

    def test_pending_shutdown_has_no_fabricated_failure(self):
        runtime, reader, _ = self.transport()
        requests = [self.request(str(index)) for index in range(3)]
        futures = [runtime.submit(row["journal_id"]) for row in requests]
        self.assertFalse(futures[0].cancel())
        for _ in requests:
            reader.readline()
        runtime.close()
        for future in futures:
            result = future.result(2)
            self.assertIsNone(result["terminal"])
            self.assertEqual(result["unconfirmed"]["error"]["code"], "transport_closed")
        self.assertEqual(runtime.pending_count, 0)

    def test_partial_frame_eof_is_unconfirmed_and_preserves_bounded_evidence(self):
        runtime, reader, writer = self.transport(max_evidence_bytes=20)
        request = self.request()
        pending = runtime.submit(request["journal_id"])
        reader.readline()
        writer.write(b'{"id":"request","outcome":')
        # Half-close the peer output without losing the request-reading side.
        duplicate = socket.socket(fileno=os.dup(writer.fileno()))
        duplicate.shutdown(socket.SHUT_WR)
        duplicate.close()
        result = pending.result(3)
        self.assertIsNone(result["terminal"])
        self.assertEqual(result["unconfirmed"]["error"]["code"], "transport_eof")
        self.assertIn("Unterminated", self.issues()[-1][1]["reason"])

    def test_pending_capacity_recovers_after_timeout_without_retaining_ids(self):
        runtime, reader, writer = self.transport(max_in_flight=2)
        rows = [self.request(str(index)) for index in range(3)]
        # Hold both deadlines until the real wire writes and capacity check
        # have completed, then run the original timeout callbacks.
        with patch("optpilot.adapter_runtime.threading.Timer") as timers:
            pending = [runtime.submit(row["journal_id"]) for row in rows[:2]]
            self.assertEqual([decode_json(reader.readline())["id"] for _ in pending], ["0", "1"])
            with self.assertRaisesRegex(ValueError, "capacity"):
                runtime.submit(rows[2]["journal_id"])
        self.assertEqual(timers.call_count, 2)
        for scheduled, future in zip(timers.call_args_list, pending):
            _, expire = scheduled.args
            expire(*scheduled.kwargs["args"])
            result = future.result(2)
            self.assertIsNone(result["terminal"])
            self.assertEqual(result["unconfirmed"]["error"]["code"], "transport_timeout")
        self.assertEqual(runtime.pending_count, 0)
        third = runtime.submit(rows[2]["journal_id"])
        self.assertEqual(decode_json(reader.readline())["id"], "2")
        self.reply(writer, "2")
        self.assertEqual(third.result(3)["terminal"]["outcome"], "ok")

    def test_diagnostics_are_drained_but_retained_bytes_are_bounded(self):
        diagnostic_read, diagnostic_write = os.pipe()
        stream = os.fdopen(diagnostic_read, "rb", buffering=0)
        runtime, reader, writer = self.transport(diagnostics=stream, max_diagnostic_bytes=23)
        producer = threading.Thread(target=lambda: (os.write(diagnostic_write, b"private" * 10000), os.close(diagnostic_write)))
        producer.start()
        request = self.request()
        future = runtime.submit(request["journal_id"])
        reader.readline()
        self.reply(writer, "request")
        self.assertEqual(future.result(3)["terminal"]["outcome"], "ok")
        producer.join(3)
        self.assertFalse(producer.is_alive())
        self.wait_for(lambda: len(runtime.diagnostics) == 23)
        self.assertEqual(runtime.diagnostics, (b"private" * 4)[:23])

    def test_reserved_binding_and_missing_schema_fail_before_bytes(self):
        request = self.request()
        with self.assertRaises(ValueError):
            save_request_progress(self.store, request["journal_id"], {"adapter_transport": {}})
        with self.assertRaises(ValueError):
            AdapterMethod(True, {"$ref": "https://invalid.example/absent"})
        runtime, reader, _ = self.transport(methods={})
        with self.assertRaises(ValueError):
            runtime.submit(request["journal_id"])
        self.assertFalse(select.select([reader], [], [], 0.05)[0])

    def process(self, mode, directory):
        script = directory / "provider.py"
        script.write_text(PROCESS)
        process = subprocess.Popen([sys.executable, str(script), str(directory), mode,
            str(Path(__file__).resolve().parents[2] / "src")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=directory)
        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
        self.addCleanup(cleanup)
        runtime = AdapterRuntime.from_process(self.store, process, environment_version=self.environment,
            provider_id="provider", deployment=DEPLOYMENT, methods=self.methods)
        self.addCleanup(runtime.close)
        return runtime, process

    def recover_process(self, mode, expected_reconciles):
        directory = self.root / mode
        directory.mkdir()
        request = self.request(mode, "open", {"mode": "connect", "config": None, "initial": None, "events": []})
        runtime, process = self.process(mode, directory)
        first = runtime.submit(request["journal_id"]).result(8)
        self.assertEqual(first["unconfirmed"]["outcome"], "unconfirmed")
        self.assertIsNone(first["terminal"])
        process.wait(timeout=3)
        runtime.close()
        recovered, second_process = self.process("normal", directory)
        second = recovered.submit(request["journal_id"]).result(8)
        self.assertEqual(second["terminal"]["value"], SESSION)
        self.assertEqual(second["request_id"], request["request_id"])
        self.assertEqual((directory / "execute.log").read_text().splitlines(), ["once"])
        reconciles = directory / "reconcile.log"
        self.assertEqual(len(reconciles.read_text().splitlines()) if reconciles.exists() else 0, expected_reconciles)
        self.assertEqual(recovered.submit(request["journal_id"]).result(), second)
        recovered.close()
        second_process.wait(timeout=3)

    def test_real_sdk_crash_after_effect_reconciles_original_native_identity(self):
        self.recover_process("crash_after_effect", 1)

    def test_real_sdk_lost_response_replays_original_terminal_without_execute(self):
        self.recover_process("drop_reply", 0)


class AdapterMethodContractTests(unittest.TestCase):
    def cases(self):
        boundary = {"position": 0, "wall_time": 0, "system_time": None}
        snapshot = {"call_id": "call", "status": "submitted", "uncertainty": False,
                    "uncertain_about": [], "result_status": "pending"}
        message = {"message_id": "message", "sender_id": "core", "system_id": "system", "sequence": 1,
                   "system_time": 0, "payload": {"type": "call", "call_id": "call", "operation": "", "arguments": None}}
        return {
            "describe": (None, DESCRIPTION),
            "open": ({"mode": "connect", "config": None, "initial": None, "events": [""]}, SESSION),
            "poll": ({"connection_id": "connection", "after": None, "limit": 1},
                     {"messages": [message], "cursor": "", "gap": False, "boundary": boundary}),
            "set_access": ({"connection_id": "connection", "assignment_id": "assignment", "expected_revision": 0,
                            "active": False, "control": None},
                           {"assignment_id": "assignment", "revision": 1, "active": False, "boundary": boundary}),
            "submit_call": ({"connection_id": "connection", "assignment_id": "assignment", "revision": 1, "message": message}, snapshot),
            "inspect_call": ({"connection_id": "connection", "call_id": "call"}, snapshot),
            "cancel_call": ({"connection_id": "connection", "call_id": "call", "cancel_id": "cancel"},
                            {"accepted": False, "snapshot": snapshot}),
            "advance": ({"connection_id": "connection", "until": {"next_event": True}}, boundary),
            "extension": ({"connection_id": "connection", "name": "snapshot", "arguments": None}, None),
            "close": ({"connection_id": "connection", "action": "disconnect"}, {"disconnected": True, "terminated": False}),
        }

    def test_all_article_method_shapes_are_closed_even_with_permissive_custom_schemas(self):
        method = AdapterMethod(True, True)
        for name, (params, value) in self.cases().items():
            with self.subTest(method=name):
                method.params(name, params)
                method.value(name, value, params)
                with self.assertRaises(ValueError):
                    method.params(name, {"extra": None} if params is None else {**params, "extra": None})
                if name != "extension":
                    with self.assertRaises(ValueError):
                        method.value(name, {**value, "extra": None}, params)

    def test_integer_clock_and_call_body_constraints_are_not_boolean_coercions(self):
        method = AdapterMethod(True, True)
        cases = self.cases()
        for name, params in (
            ("poll", {**cases["poll"][0], "limit": True}),
            ("advance", {"connection_id": "connection", "until": {"seconds": True}}),
            ("advance", {"connection_id": "connection", "until": {"next_event": 1}}),
            ("open", {**cases["open"][0], "initial": 0}),
            ("submit_call", {**cases["submit_call"][0], "message": {**cases["submit_call"][0]["message"],
                              "payload": {"type": "event", "event": "", "data": None}}}),
        ):
            with self.subTest(method=name), self.assertRaises(ValueError):
                method.params(name, params)


if __name__ == "__main__":
    unittest.main()
