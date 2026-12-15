"""Actual frozen ProgramRef processes, private broker RPC and original recovery."""

import copy
import os
from pathlib import Path
import select
import socket
import struct
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_batch_adapter import DurableBroker
from optpilot._batch_adapter_host_rpc import ChannelClosed, MAX_FRAME, Peer
from optpilot._evaluation_requests import accept_request
from optpilot.batch_adapter_runtime import BatchAdapterHost, resolve_batch_host
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.sdk.protocol import decode_json, encode_json


ENTRY = '''
import os, pathlib, sys
assert pathlib.Path('entry.py').is_file(), 'wrong source cwd'
assert 'BATCH_TEST_SECRET' not in os.environ, 'ambient secret leaked'
assert 'OPTPILOT_STORE' not in os.environ, 'Core store leaked'
assert os.stat('entry.py').st_mode & 0o222 == 0, 'source is writable'
sys.stderr.write('actual-declared-entry\\n')
from optpilot._batch_adapter_host import main
raise SystemExit(main())
'''


@unittest.skipUnless(os.name == "posix", "Batch host requires inherited POSIX descriptors")
class BatchAdapterRuntimeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.store = cls.root / "store"
        cls.source = cls.root / "source"
        cls.source.mkdir()
        (cls.source / "entry.py").write_text(ENTRY)
        cls.program = {"source": freeze_directory(cls.store, cls.source), "command": ["python3", "entry.py"],
                       "options_schema": {"type": "null"}}
        cls.interface = cls.save("EnvironmentInterface", {"operations": {"evaluate": {
            "arguments_schema": {"type": "integer"}, "result_schema": {"type": ["integer", "null"]},
            "call_mode": "proactive"}}, "events": {}})
        cls.environment = cls.save_environment(cls.program)
        cls.configuration = {"purpose": "actual-host-integration"}
        cls.resolution = resolve_batch_host(cls.store, cls.environment, deployment=cls.configuration)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    @classmethod
    def save(cls, kind, spec):
        return register_definition(cls.store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec},
                                   artifact_id="host-test-" + uuid4().hex)["ref"]

    @classmethod
    def save_environment(cls, program):
        return cls.save("Environment", {"environment_interface": cls.interface, "implementation": program,
            "mode": "create", "config": {"opaque": ["fixed", 1]}, "backends": {}})

    def setUp(self):
        self.state = self.root / ("state-" + uuid4().hex)
        self.broker = DurableBroker(self.state)
        self.host = None
        self.counter = 0
        self.positions = {}

    def start(self, **kwargs):
        values = {"state_dir": self.state, "deployment": self.configuration, "coordinator_id": "test-coordinator",
                  "broker_factory": lambda provider, deployment: self.broker, "resolution": self.resolution,
                  "startup_timeout": 5}
        values.update(kwargs)
        environment = values.pop("environment", self.environment)
        self.host = BatchAdapterHost(self.store, environment, **values)
        self.addCleanup(self.host.close)
        return self.host

    def wire(self, method, params, identity=None):
        self.counter += 1
        request = {"id": identity or "host-request-" + str(self.counter), "method": method, "params": params}
        self.host.process.stdin.write(encode_json(request) + b"\n")
        self.assertTrue(select.select([self.host.process.stdout], [], [], 10)[0], "Provider did not reply")
        line = self.host.process.stdout.readline(1024 * 1024)
        self.assertTrue(line, "Provider exited before public reply")
        return decode_json(line)

    def open(self):
        result = self.wire("open", {"mode": "create", "config": {"opaque": ["fixed", 1]}, "initial": None, "events": []}, "open")
        self.assertEqual(result["outcome"], "ok", result)
        self.session = result["value"]
        self.connection = self.session["connection_id"]
        return result

    def ack(self):
        polled = self.wire("poll", {"connection_id": self.connection, "after": None, "limit": 100})["value"]
        for message in polled["messages"]:
            self.positions.setdefault(message["message_id"], len(self.positions) + 1)
        receipt = {"receipt_id": uuid4().hex, "provider_id": self.host.provider_id,
                   "connection_id": self.connection, "system_id": self.session["system_id"], "cursor": polled["cursor"],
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

    def submit(self, identity="submit"):
        message = {"message_id": "core-message", "sender_id": "core-sender", "system_id": self.session["system_id"],
                   "sequence": 1, "system_time": None,
                   "payload": {"type": "call", "call_id": "call", "operation": "evaluate", "arguments": 4}}
        return self.wire("submit_call", {"connection_id": self.connection, "assignment_id": "assignment", "revision": 1,
                                        "message": message}, identity)

    def test_actual_declared_command_uses_frozen_source_and_private_metadata(self):
        with patch.dict(os.environ, {"BATCH_TEST_SECRET": "do-not-forward", "OPTPILOT_STORE": "/private/core"}):
            host = self.start()
        opened = self.open()
        metadata = host.session_metadata(self.connection)
        self.assertEqual(metadata["system_id"], opened["value"]["system_id"])
        self.assertEqual(metadata["provider_id"], host.provider_id)
        self.assertNotIn("sender_id", opened["value"])
        self.assertEqual(set(self.wire("describe", None)), {"id", "outcome", "value"})
        self.assertEqual(host.process.stderr.readline(), b"actual-declared-entry\n")
        self.assertEqual(host.resolution["program"], self.program)
        self.assertEqual(host.deployment, self.resolution)
        host.close()
        self.assertIsNotNone(host.process.returncode)
        self.assertFalse(Path(host._temporary.name).exists())

    def test_private_broker_observation_public_result_and_control_receipt(self):
        self.start()
        self.open()
        self.grant()
        self.broker.status, self.broker.result_status, self.broker.result = "succeeded", "available", 0
        result = self.submit()
        self.assertEqual(result["value"]["result"], 0)
        self.assertEqual(self.broker.count(), 1)
        self.assertEqual(self.broker.submits[0]["provider_id"], self.host.provider_id)
        receipt = self.ack()
        self.assertGreater(len(receipt["messages"]), 0)
        self.assertEqual(self.host.acknowledge(receipt), receipt)

    def test_parent_broker_failure_reconciles_after_actual_provider_restart(self):
        self.start()
        self.open()
        self.grant()
        self.broker.fail_after = True
        self.assertEqual(self.submit()["outcome"], "unconfirmed")
        original_id = self.host.provider_id
        self.host.process.kill()
        self.host.process.wait(timeout=5)
        self.host.close()
        self.start(resolution=None)
        self.assertEqual(self.host.provider_id, original_id)
        result = self.submit()
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(self.broker.count(), 1)
        self.assertEqual(len({intent["submission_id"] for intent in self.broker.submits}), 1)

    def test_terminal_public_reply_reopens_without_another_broker_call(self):
        self.start()
        original = self.open()
        self.grant()
        result = self.submit()
        count = len(self.broker.submits)
        self.host.close()
        self.start(resolution=None)
        self.assertEqual(self.open(), original)
        self.assertEqual(self.submit(), result)
        self.assertEqual(len(self.broker.submits), count)

    def test_private_channel_loss_exits_provider_and_releases_lock(self):
        host = self.start()
        self.open()
        host._peer.close()
        self.assertEqual(host.process.wait(timeout=5), 71)
        host.close()
        self.start(resolution=None)
        self.assertEqual(self.open()["value"], self.session)

    def test_second_live_host_and_changed_deployment_cannot_adopt_provider(self):
        host = self.start()
        with self.assertRaisesRegex(ValueError, "still owns"):
            self.start()
        self.host = host
        self.open()
        host.close()
        with self.assertRaises(ValueError):
            self.start(deployment={"different": True})
        self.start(resolution=None)
        self.assertEqual(self.host.provider_id, host.provider_id)

    def test_fixed_resolution_rejects_forged_source_or_interpreter_before_process(self):
        for field in ("program", "interpreter"):
            changed = copy.deepcopy(self.resolution)
            if field == "program":
                changed[field]["command"] = ["python3", "different.py"]
            else:
                changed[field]["sha256"] = "0" * 64
            with self.assertRaises(ValueError), patch("subprocess.Popen", side_effect=AssertionError("must not launch")):
                self.start(resolution=changed)

    def test_python_flags_cannot_bypass_fixed_runtime_imports(self):
        for flag in ("-I", "-E", "-S", "-P", "-Es"):
            program = {**self.program, "command": ["python3", flag, "entry.py"]}
            environment = self.save_environment(program)
            resolution = {**self.resolution, "program": program, "environment_version": environment}
            with self.assertRaisesRegex(ValueError, "unsupported"), patch("subprocess.Popen", side_effect=AssertionError("must not launch")):
                self.start(environment=environment, resolution=resolution)

    def test_external_script_and_options_with_operands_are_not_implicit_runtime_grants(self):
        for arguments in ([str(self.source / "entry.py")], ["../entry.py"], ["-W", "ignore", "-I", "entry.py"]):
            program = {**self.program, "command": ["python3", *arguments]}
            environment = self.save_environment(program)
            resolution = {**self.resolution, "program": program, "environment_version": environment}
            with self.assertRaises(ValueError), patch("subprocess.Popen", side_effect=AssertionError("must not launch")):
                self.start(environment=environment, resolution=resolution)

    def test_non_entrypoint_command_is_actually_executed_and_cannot_fake_handshake(self):
        program = {**self.program, "command": ["python3", "-c", "raise SystemExit(23)"]}
        environment = self.save_environment(program)
        resolution = {**self.resolution, "program": program, "environment_version": environment}
        with self.assertRaisesRegex(RuntimeError, "startup handshake"):
            self.start(environment=environment, resolution=resolution)
        self.assertFalse(list(self.state.glob("run-*")))

    def test_attach_to_actual_core_adapter_runtime_journals_real_describe_reply(self):
        host = self.start()
        runtime = host.attach()
        request = accept_request(self.store, channel="adapter", scope_id="", request_id="host-describe-" + uuid4().hex,
                                 method="describe", params=None, environment_version=self.environment)
        result = runtime.submit(request["journal_id"], timeout=5).result(timeout=10)
        self.assertEqual(result["terminal"]["outcome"], "ok")
        self.assertEqual(result["terminal"]["value"]["open_modes"], ["create"])
        self.assertEqual(result["progress"]["adapter_transport"]["binding"],
                         {"provider_id": host.provider_id, "deployment": host.deployment})
        with self.assertRaises(ValueError):
            host.attach()

    def test_private_rpc_rejects_oversized_frame_without_invoking_handler(self):
        local, remote = socket.socketpair()
        called = []
        peer = Peer(local, lambda method, params: called.append(method))
        self.addCleanup(peer.close)
        self.addCleanup(remote.close)
        remote.sendall(struct.pack("!I", MAX_FRAME + 1))
        self.assertTrue(peer.closed.wait(3))
        self.assertEqual(called, [])
        with self.assertRaises(ChannelClosed):
            peer.call("never", None)


if __name__ == "__main__":
    unittest.main()
