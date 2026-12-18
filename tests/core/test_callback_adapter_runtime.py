"""Actual frozen callback ProgramRef subprocesses and private receipt handoff."""

import os
from pathlib import Path
import select
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from interactive_job_shop_fixture import FIXTURE, INITIAL, INITIALIZATION_SCHEMA, register_interactive_environment
from optpilot.callback_adapter_runtime import CallbackAdapterHost, _callback_path, resolve_callback_host
from optpilot._batch_adapter_host_rpc import ChannelClosed
from optpilot._batch_coordinator import committed_callback_receipt
from optpilot._evaluation_advances import confirm_callback_advance
from optpilot._evaluation_records import close_connection, ingest_poll, register_callback_message_stream, register_connection, read_message_records
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_requests import lookup_request
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.sdk.protocol import decode_json, encode_json


@unittest.skipUnless(os.name == "posix", "Inherited private capability requires POSIX")
class CallbackAdapterRuntimeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.store = cls.root / "store"
        cls.fixture = register_interactive_environment(cls.store)
        cls.environment = cls.fixture["environment"]
        cls.deployment = {"fixture": "real-callback-model"}
        cls.resolution = resolve_callback_host(cls.store, cls.environment, deployment=cls.deployment,
                                               initialization_schema=INITIALIZATION_SCHEMA)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        self.state = self.root / ("run-" + uuid4().hex)
        self.counter, self.positions = 0, {}
        self.host = None

    def start(self, *, environment=None, resolution=None):
        self.host = CallbackAdapterHost(self.store, environment or self.environment, state_dir=self.state,
            deployment=self.deployment, coordinator_id="coordinator", resolution=resolution or self.resolution, startup_timeout=10)
        self.addCleanup(self.host.close)
        return self.host

    def wire(self, method, params, identity=None):
        self.counter += 1
        request = {"id": identity or "wire-" + str(self.counter), "method": method, "params": params}
        self.host.process.stdin.write(encode_json(request) + b"\n")
        self.assertTrue(select.select([self.host.process.stdout], [], [], 15)[0], "Callback provider did not respond")
        line = self.host.process.stdout.readline(1024 * 1024)
        self.assertTrue(line, "Provider exited before replying")
        return decode_json(line)

    def open(self):
        result = self.wire("open", {"mode": "create", "config": {}, "initial": INITIAL,
                                  "events": ["temperature", "job_completed"]}, "open")
        self.assertEqual(result["outcome"], "ok", result)
        self.session = result["value"]
        self.connection = self.session["connection_id"]
        return result

    def poll(self, *, connection=None, after=None, limit=1000):
        return self.wire("poll", {"connection_id": connection or self.connection, "after": after, "limit": limit})["value"]

    def ack(self, *, connection=None):
        connection = connection or self.connection
        polled = self.poll(connection=connection)
        for envelope in polled["messages"]:
            self.positions.setdefault(envelope["message_id"], len(self.positions) + 1)
        receipt = {"receipt_id": "receipt-" + uuid4().hex, "provider_id": self.host.provider_id,
            "system_id": self.session["system_id"], "connection_id": connection, "cursor": polled["cursor"],
            "boundary": {"position": len(self.positions), "wall_time": time.time(), "system_time": None},
            "messages": [{**{key: item[key] for key in ("message_id", "sender_id", "sequence")},
                          "position": self.positions[item["message_id"]]} for item in polled["messages"]]}
        self.assertEqual(self.host.acknowledge(receipt), receipt)
        return receipt

    def grant(self):
        params = {"connection_id": self.connection, "assignment_id": "assignment", "expected_revision": 0,
                  "active": True, "control": None}
        self.assertEqual(self.wire("set_access", params, "grant")["outcome"], "unconfirmed")
        self.ack()
        self.assertEqual(self.wire("set_access", params, "grant")["outcome"], "ok")

    def advance(self, identity):
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.wire("advance", params, identity)["outcome"], "unconfirmed")
        self.ack()
        result = self.wire("advance", params, identity)
        self.assertEqual(result["outcome"], "ok", result)
        return result

    def submission(self):
        return {"connection_id": self.connection, "assignment_id": "assignment", "revision": 1,
            "message": {"message_id": "core-call", "sender_id": "core", "sequence": 1, "system_id": self.session["system_id"],
                        "system_time": None, "payload": {"type": "call", "call_id": "c1", "operation": "dispatch",
                            "request_id": "dispatch:J17", "arguments": {"job": "J17", "machine": "M1"}}}}

    def test_callback_path_exposes_system_tools_without_inheriting_user_commands(self):
        with patch.dict(os.environ, PATH="/untrusted"):
            path = _callback_path(sys.executable)
        self.assertEqual(path.split(os.pathsep)[0], str(Path(sys.executable).parent))
        self.assertNotIn("/untrusted", path.split(os.pathsep))
        if sys.platform == "darwin":
            self.assertEqual(shutil.which("sysctl", path=path), "/usr/sbin/sysctl")
        else:
            self.assertNotIn("/usr/sbin", path.split(os.pathsep))

    def test_actual_declared_model_requests_and_results_over_public_wire(self):
        with patch.dict(os.environ, {"OPTPILOT_STORE": "/private/core", "CALLBACK_SECRET": "not-forwarded"}):
            self.start()
        self.open()
        self.grant()
        self.assertEqual(self.host.resolution["program"], self.fixture["program"])
        metadata = self.host.session_metadata(self.connection)
        self.assertEqual(metadata["provider_id"], self.host.provider_id)
        self.advance("arrivals")
        requests = [row for row in self.poll()["messages"] if row["payload"]["type"] == "operation_requested"]
        self.assertEqual([row["payload"]["request_id"] for row in requests], ["dispatch:J17", "dispatch:J18"])
        submitted = self.wire("submit_call", self.submission(), "submit")
        self.assertEqual(submitted["value"]["status"], "running")
        self.advance("finish")
        current = self.wire("inspect_call", {"connection_id": self.connection, "call_id": "c1"})["value"]
        self.assertEqual(current["result"]["duration"], INITIAL["jobs"][0]["work"]["M1"])
        self.assertEqual(self.wire("submit_call", self.submission(), "submit"), submitted)
        self.host.close()
        self.assertIsNotNone(self.host.process.returncode)
        self.assertFalse(Path(self.host._temporary.name).exists())

    def test_actual_provider_restart_retains_pending_advance_and_stable_outbox(self):
        self.start()
        self.open()
        self.grant()
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.wire("advance", params, "arrivals")["outcome"], "unconfirmed")
        original, provider = self.poll()["messages"], self.host.provider_id
        self.host.process.kill()
        self.host.process.wait(timeout=5)
        self.host.close()
        self.start()
        self.assertEqual(self.host.provider_id, provider)
        self.assertEqual(self.wire("advance", params, "arrivals")["outcome"], "unconfirmed")
        self.assertEqual(self.poll()["messages"], original)
        self.ack()
        self.assertEqual(self.wire("advance", params, "arrivals")["outcome"], "ok")

    def test_real_connections_share_model_history_and_retain_independent_cursors(self):
        self.start()
        self.open()
        configuration = {"system_id": self.session["system_id"]}
        connect = {"mode": "connect", "config": configuration, "initial": None,
                   "events": ["job_completed", "temperature"]}
        self.assertEqual(self.wire("describe", None)["value"]["open_modes"], ["create", "connect"])
        self.assertEqual(self.wire("open", {**connect, "events": []})["outcome"], "unsupported")
        self.assertEqual(self.wire("open", {**connect, "config": {"system_id": "unknown"}})["outcome"], "rejected")
        opened = self.wire("open", connect, "join-world")
        self.assertEqual(opened["outcome"], "ok", opened)
        peer = opened["value"]["connection_id"]
        self.assertNotEqual(peer, self.connection)
        self.assertEqual(opened["value"]["system_id"], self.session["system_id"])
        self.assertNotEqual(self.host.session_metadata(peer)["sender_id"], self.host.session_metadata(self.connection)["sender_id"])

        first_advance = {"connection_id": self.connection, "until": {"next_event": True}}
        peer_advance = {"connection_id": peer, "until": {"next_event": True}}
        self.assertEqual(self.wire("advance", first_advance, "arrivals")["outcome"], "unconfirmed")
        self.assertEqual(self.wire("advance", peer_advance, "peer-blocked")["error"]["code"], "advance_pending")
        left = self.poll(limit=1)
        right = self.poll(connection=peer, limit=2)
        self.assertEqual(left["messages"][0]["payload"], right["messages"][0]["payload"])
        self.assertNotEqual(left["messages"][0]["message_id"], right["messages"][0]["message_id"])
        left_source = self.host.source_metadata(self.connection, [left["messages"][0]["message_id"]])
        right_source = self.host.source_metadata(peer, [right["messages"][0]["message_id"]])
        self.assertEqual(left_source["messages"][0]["source"], right_source["messages"][0]["source"])
        self.assertEqual(self.wire("poll", {"connection_id": peer, "after": left["cursor"], "limit": 1})["outcome"], "rejected")
        creator_request = self.poll(after=left["cursor"], limit=1)["messages"][0]["payload"]
        peer_request = right["messages"][1]["payload"]
        self.assertEqual(creator_request["data"], peer_request["data"])
        self.assertNotEqual(creator_request["request_id"], peer_request["request_id"])
        peer_receipt = self.ack(connection=peer)
        substituted = {**peer_receipt, "connection_id": self.connection, "cursor": self.poll()["cursor"],
                       "receipt_id": "bad-coordinator-position", "messages": [
                           {**item, "position": len(peer_receipt["messages"]) - index}
                           for index, item in enumerate(peer_receipt["messages"])]}
        with self.assertRaisesRegex(ChannelClosed, "BatchConflict"):
            self.host.acknowledge(substituted)
        self.assertEqual(self.wire("advance", first_advance, "arrivals")["outcome"], "unconfirmed")
        self.ack()
        self.assertEqual(self.wire("advance", first_advance, "arrivals")["outcome"], "ok")

        self.assertEqual(self.wire("close", {"connection_id": self.connection, "action": "terminate"})["error"]["code"],
                         "shared_connections_active")
        self.assertEqual(self.wire("close", {"connection_id": peer, "action": "terminate"})["outcome"], "unsupported")
        creator_snapshot = self.poll()
        closed = self.wire("close", {"connection_id": self.connection, "action": "disconnect"}, "disconnect-creator")
        self.assertEqual(closed["value"], {"disconnected": True, "terminated": False})
        self.assertEqual(self.wire("advance", first_advance, "creator-finished")["outcome"], "rejected")

        params = {"connection_id": peer, "assignment_id": "peer-assignment", "expected_revision": 0,
                  "active": True, "control": None}
        self.assertEqual(self.wire("set_access", params, "peer-grant")["outcome"], "unconfirmed")
        self.ack(connection=peer)
        self.assertEqual(self.wire("set_access", params, "peer-grant")["outcome"], "ok")
        submission = {**self.submission(), "connection_id": peer, "assignment_id": "peer-assignment"}
        submission["message"]["payload"]["request_id"] = peer_request["request_id"]
        self.assertEqual(self.wire("submit_call", submission, "peer-reply")["value"]["status"], "running")
        self.assertEqual(self.wire("inspect_call", {"connection_id": self.connection, "call_id": "c1"})["outcome"], "rejected")
        self.assertEqual(self.wire("advance", peer_advance, "peer-blocked")["outcome"], "unconfirmed")
        peer_history = self.poll(connection=peer)
        self.assertGreater(len(peer_history["messages"]), len(creator_snapshot["messages"]))
        self.assertEqual(self.poll()["messages"], creator_snapshot["messages"])

        provider = self.host.provider_id
        self.host.process.kill()
        self.host.process.wait(timeout=5)
        self.host.close()
        self.start()
        self.assertEqual(self.host.provider_id, provider)
        self.assertEqual(self.wire("open", connect, "join-world"), opened)
        self.assertEqual(self.wire("close", {"connection_id": self.connection, "action": "disconnect"}, "disconnect-creator"), closed)
        replayed = self.poll(connection=peer)
        self.assertEqual((replayed["cursor"], replayed["messages"]), (peer_history["cursor"], peer_history["messages"]))
        self.ack(connection=peer)
        self.assertEqual(self.wire("advance", peer_advance, "peer-blocked")["outcome"], "ok")
        current = self.wire("inspect_call", {"connection_id": peer, "call_id": "c1"})["value"]
        self.assertEqual(current["result"]["duration"], INITIAL["jobs"][0]["work"]["M1"])

    def test_actual_exit_after_native_acceptance_before_method_reply_does_not_repeat(self):
        source = self.root / ("fault-source-" + uuid4().hex)
        shutil.copytree(FIXTURE / "environment", source)
        (source / "fault.py").write_text('''
import os
from model import JobShopModel
from optpilot.sdk.callback_adapter import CallbackAdapter
from optpilot._callback_adapter_host import main
original = CallbackAdapter._submit_call
def interrupted(self, *args):
    result = original(self, *args)
    marker = self.store.directory / 'injected-once'
    if not marker.exists():
        marker.write_text('committed')
        os._exit(84)
    return result
CallbackAdapter._submit_call = interrupted
raise SystemExit(main(JobShopModel()))
''')
        original = read_definition(self.store, self.environment)
        document = {"$schema": DEFINITION_SCHEMA, "kind": "Environment", "spec": original["document"]["spec"]}
        document["spec"]["implementation"] = {"source": freeze_directory(self.store, source), "command": ["python3", "fault.py"], "options_schema": {"type": "null"}}
        environment = register_definition(self.store, document, artifact_id="fault-environment")["ref"]
        resolution = resolve_callback_host(self.store, environment, deployment=self.deployment, initialization_schema=INITIALIZATION_SCHEMA)
        self.start(environment=environment, resolution=resolution)
        self.open()
        self.grant()
        self.advance("arrivals")
        request = {"id": "submit", "method": "submit_call", "params": self.submission()}
        self.host.process.stdin.write(encode_json(request) + b"\n")
        self.assertEqual(self.host.process.wait(timeout=15), 84)
        self.host.close()
        self.start(environment=environment, resolution=resolution)
        submitted = self.wire("submit_call", self.submission(), "submit")
        self.assertEqual(submitted["value"]["status"], "running")
        self.assertEqual(sum(row["payload"]["type"] == "call" for row in self.poll()["messages"]), 1)
        self.advance("finish")
        value = self.wire("inspect_call", {"connection_id": self.connection, "call_id": "c1"})["value"]
        self.assertEqual(value["result"]["duration"], INITIAL["jobs"][0]["work"]["M1"])

    def test_second_host_cannot_adopt_active_provider_and_receipt_is_private(self):
        self.start()
        self.open()
        with self.assertRaises(ValueError):
            CallbackAdapterHost(self.store, self.environment, state_dir=self.state, deployment=self.deployment,
                coordinator_id="coordinator", resolution=self.resolution)
        response = self.wire("acknowledge", {})
        self.assertEqual(response["outcome"], "unsupported")
        self.assertEqual(self.wire("extension", {"connection_id": self.connection, "name": "snapshot", "arguments": None})["outcome"], "unsupported")

    def test_boundary_acknowledgement_uses_actual_committed_core_records(self):
        self.start()
        source = self.fixture["program"]["source"]
        evaluation = {"$schema": DEFINITION_SCHEMA, "kind": "Evaluation", "spec": {
            "instances": [], "participants": {}, "assignments": [],
            "procedure": {"source": source, "command": ["python3", "-c", "import sys; sys.stdin.readline()"],
                          "options_schema": {"type": "null"}}, "procedure_options": None,
            "environments": {"simulation": self.environment}, "permissions": {"source": source,
                "command": ["python3", "-c", "import json,sys; json.load(sys.stdin); print('true')"]},
            "trials": {}, "budget": {"limits": []}, "report": {}}}
        ref = register_definition(self.store, evaluation, artifact_id="receipt-evaluation")["ref"]
        run = allocate_evaluation(self.store, ref, {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings",
            "spec": {"backends": {}, "participants": {}}})["id"]
        admit_evaluation(self.store, run, resolution={})
        transport = self.host.attach()
        def dispatch(method, params, connection=None):
            journal = accept_request(self.store, channel="adapter", scope_id="", request_id="actual-" + uuid4().hex,
                method=method, params=params, evaluation_run_id=run, environment_version=self.environment, connection_id=connection)
            return transport.submit(journal["journal_id"], timeout=5).result(6)
        description = dispatch("describe", None)["terminal"]["value"]
        opened = dispatch("open", {"mode": "create", "config": {}, "initial": INITIAL, "events": ["temperature", "job_completed"]})
        connection = register_connection(self.store, open_journal_id=opened["journal_id"], adapter_description=description,
                                        resolution={"provider_id": self.host.provider_id, "deployment": self.host.deployment})
        identity = connection["connection_id"]
        metadata = self.host.session_metadata(identity)
        register_callback_message_stream(self.store, connection_id=identity, sender_id=metadata["sender_id"], coordinator_id="coordinator")
        advance = dispatch("advance", {"connection_id": identity, "until": {"next_event": True}}, identity)
        self.assertIsNone(advance["terminal"])
        cursor = None
        for index in range(2):
            polled = dispatch("poll", {"connection_id": identity, "after": cursor, "limit": 2}, identity)
            value = polled["terminal"]["value"]
            self.assertEqual(len(value["messages"]), 2)
            self.assertEqual(value["boundary"]["system_time"], 0 if index else None)
            cursor = value["cursor"]
            ingestion = ingest_poll(self.store, poll_journal_id=polled["journal_id"], coordinator_id="coordinator")
            receipt = committed_callback_receipt(self.store, polled["journal_id"], provider_id=self.host.provider_id,
                                                 deployment=self.host.deployment, coordinator_id="coordinator")
            self.assertEqual(receipt["boundary"], ingestion["ingestion_boundary"])
            self.host.acknowledge(receipt)
            if index == 0:
                pending = transport.submit(advance["journal_id"], timeout=5).result(6)
                self.assertIsNone(pending["terminal"])
        confirmed = transport.submit(advance["journal_id"], timeout=5).result(6)
        self.assertEqual(confirmed["terminal"]["outcome"], "ok")
        self.assertEqual(confirmed["terminal"]["value"]["position"], 4)
        self.assertEqual(confirmed["terminal"]["value"]["system_time"], 0)
        checkpoint = confirm_callback_advance(self.store, advance["journal_id"], provider_id=self.host.provider_id,
                                              deployment=self.host.deployment, coordinator_id="coordinator")
        self.assertEqual(checkpoint["poll_journal_id"], polled["journal_id"])
        self.assertEqual(checkpoint["boundary"], confirmed["terminal"]["value"])
        records = read_message_records(self.store, connection["system_id"])
        self.assertEqual([row["position"] for row in records if row["payload"]["type"] == "operation_requested"], [2, 4])
        # Both pages reached Core without source side-channel persistence. A
        # later coordinator acknowledgement must repair all original pages.
        coordinator = InteractionCoordinator(self.store, run, environment_version=self.environment,
            coordinator_id="coordinator", host=self.host, transport=transport, function_backend=None, candidates=None)
        closed = dispatch("close", {"connection_id": identity, "action": "terminate"}, identity)
        close_connection(self.store, close_journal_id=closed["journal_id"], coordinator_id="coordinator")
        # Source persistence and ack can resume after closure without another
        # native poll or a fabricated fresh ingestion boundary.
        with patch.object(self.host, "acknowledge", side_effect=RuntimeError("lost after source persistence")), \
                patch.object(transport, "submit", side_effect=AssertionError("No fresh poll after closure")):
            with self.assertRaisesRegex(RuntimeError, "lost after source persistence"):
                coordinator.poll(identity)
        from optpilot._experiment_store import database
        with database(self.store) as db:
            pages = [row[0] for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE method='poll' AND connection_id=?",
                                                 (identity,))]
        self.assertEqual(len(pages), 2)
        for page in pages:
            progress = lookup_request(self.store, page)["progress"]
            self.assertEqual(progress["callback_sources"]["record_ids"], progress["record_ingestion"]["record_ids"])
            self.assertEqual(len(progress["callback_sources"]["metadata"]["messages"]), 2)
        with patch.object(transport, "submit", side_effect=AssertionError("No fresh poll after closure")):
            self.assertEqual(coordinator.poll(identity), ingestion["ingestion_boundary"])
            self.assertEqual(coordinator.poll(identity), ingestion["ingestion_boundary"])
        with database(self.store) as db:
            self.assertEqual([row[0] for row in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE method='poll' AND connection_id=? ORDER BY rowid",
                (identity,))], pages)
