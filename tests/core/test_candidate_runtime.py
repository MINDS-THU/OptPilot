"""Candidate provider contract and lost-dispatch guards without invoking Docker."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import ValidationError

from optpilot._candidate_channel_store import SCHEMA as CHANNEL_SCHEMA, ChannelStore
from optpilot._content_identity import request_digest
from optpilot._database_migrations import open_database
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot._docker_execution_journal import Journal, SubmissionConflict
from optpilot._native_docker_engine import DockerEngineAuthorityError
from optpilot.candidate_runtime import CandidateDockerBackend, candidate_replay_id, freeze_candidate_sdk
from optpilot.definition_resources import freeze_directory
from optpilot.sdk import candidate_protocol
from optpilot.sdk.candidate_protocol import decode_json, encode_json


IMAGE = "sha256:" + "1" * 64


@unittest.skipUnless(os.name == "posix", "Candidate native authority requires POSIX")
class CandidateRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "main.py").write_text("raise AssertionError('unit tests never execute this program')\n")
        self.program = {"source": freeze_directory(self.store, source), "command": ["python", "main.py"], "options_schema": {"type": "null"}}
        self.backend = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
        self.value = {"program": self.program, "start": {"message_id": "start", "sequence": 1,
            "payload": {"type": "program_started", "program_run_id": "actor", "role": "candidate", "options": None}},
            "sdk": freeze_candidate_sdk(self.store), "resources": []}

    def ready(self):
        with patch.object(self.backend, "_connect", return_value={}):
            value = self.backend.prepare(self.value, [])
        self.assertTrue(value["ready"], value)
        return value["request"]

    def test_missing_backend_is_explicitly_not_ready_without_native_dispatch(self):
        with patch.object(self.backend, "_connect", side_effect=OSError("missing")), patch.object(self.backend, "_command") as command:
            prepared = self.backend.prepare(self.value, [])
        self.assertFalse(prepared["ready"])
        self.assertNotIn("request", prepared)
        command.assert_not_called()

    def test_candidate_readiness_pins_legacy_cli_authority(self):
        socket_path = self.root / "docker.sock"
        socket_path.touch()
        endpoint = "unix://" + str(socket_path)
        info = {"id": "original-daemon", "os": "linux"}
        image = {"Id": IMAGE, "Os": "linux"}

        def response(value):
            return SimpleNamespace(returncode=0, stdout=encode_json(value))

        with (patch.dict(os.environ, {"DOCKER_HOST": endpoint}),
              patch("optpilot.docker_execution_backend.stat.S_ISSOCK", return_value=True),
              patch("optpilot.candidate_runtime.NativeDockerEngine",
                    side_effect=AssertionError("Candidate attempted to use the native reader")),
              patch("optpilot.candidate_runtime.run_process", side_effect=[response(info), response([image])]) as command):
            prepared = self.backend.prepare(self.value, [])

        self.assertTrue(prepared["ready"], prepared)
        self.assertEqual(self.backend.journal.endpoint_identity(), {"endpoint": endpoint, "daemon_id": info["id"]})
        calls = [call.args[0] for call in command.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call[:3] == [self.backend.executable, "--host", endpoint] for call in calls))
        self.assertEqual(calls[0][3:5], ["info", "--format"])
        self.assertEqual(calls[1][3:], ["image", "inspect", IMAGE])

    def test_native_reads_use_fresh_isolation_and_cli_identity_before_original_effects(self):
        backend = CandidateDockerBackend(**{**self.backend.config, "state_dir": str(self.root / "native"),
                                           "native_engine_reads": True})
        endpoint = "unix://" + str(self.root / "docker.sock")
        daemon = "original-daemon"
        container_id = "a" * 64
        image = {"Id": IMAGE, "Os": "linux"}
        reader = Mock(spec=("identity", "inspect_image", "inspect_container", "close"))
        reader.identity.return_value = SimpleNamespace(daemon_id="original-daemon")
        reader.inspect_image.return_value = image
        observed = []
        start = "2026-01-02T03:04:05Z"

        def cli(command, *, input, **kwargs):
            self.assertEqual(command[:3], [backend.executable, "--host", endpoint])
            op = command[3:5]
            observed.append(op)
            if op == ["info", "--format"]:
                return SimpleNamespace(returncode=0, stdout=encode_json({"id": daemon, "os": "linux"}))
            self.assertEqual(observed[-2], ["info", "--format"])
            if op in (["container", "create"], ["container", "start"]):
                self.assertEqual(backend.journal.read("original")["phase"], op[1] + "_intent")
                if op[1] == "start":
                    native["State"] = {"Status": "running", "StartedAt": start}
                return SimpleNamespace(returncode=0, stdout=b"")
            self.assertEqual(op, ["container", "exec"])
            message = decode_json(input)
            if message["method"] == "deliver":
                value = {"message_id": message["params"]["message_id"], "sequence": message["params"]["sequence"], "phase": "sent"}
            elif message["method"] == "poll":
                self.assertEqual(message["params"], {"after_sequence": 0, "limit": 100})
                value = []
            else:
                self.assertEqual(message, {"method": "inspect", "params": None})
                value = {"status": "running", "uncertainty": False}
            return SimpleNamespace(returncode=0, stdout=encode_json({"ok": True, "value": value}))

        def select(instance):
            instance._endpoint = endpoint
            return endpoint

        with (patch("optpilot.candidate_runtime._local_docker_endpoint", side_effect=select),
              patch("optpilot.candidate_runtime.NativeDockerEngine", return_value=reader) as engine,
              patch("optpilot.candidate_runtime.run_process", side_effect=cli)):
            prepared = backend.prepare(self.value, [])
            self.assertTrue(prepared["ready"], prepared)
            request = prepared["request"]
            mounts = [{"Type": "bind", "RW": False, "Destination": "/optpilot/" + leaf,
                       "Source": str(backend._jobs / backend._name("original") / leaf)}
                      for leaf in ("source", "runtime", "sdk", "resources")]
            native = {"Id": container_id, "Image": IMAGE, "State": {"Status": "created"}, "Mounts": mounts,
                      "Config": {"Labels": {"optpilot.candidate": backend.backend_id,
                                           "optpilot.request": request_digest(request)}, "User": "0:0",
                                 "Entrypoint": ["/usr/local/bin/python3"], "Cmd": ["-I", "-B", "/optpilot/runtime/guardian.py"],
                                 "WorkingDir": "/optpilot/runtime", "Healthcheck": {"Test": ["NONE"]}},
                      "HostConfig": {"ReadonlyRootfs": True, "NetworkMode": "none", "CapDrop": ["ALL"],
                                     "CapAdd": ["SETUID", "SETGID", "KILL"], "SecurityOpt": ["no-new-privileges"],
                                     "Memory": 268435456, "NanoCpus": 1000000000, "PidsLimit": 64, "IpcMode": "private",
                                     "Tmpfs": backend._tmpfs({"request": request}), "RestartPolicy": {"Name": "no"},
                                     "LogConfig": {"Type": "none"}, "Mounts": [{"BindOptions": {"NonRecursive": True}}] * 4}}
            reader.inspect_container.side_effect = lambda _: deepcopy(native)
            self.assertEqual(backend.submit("original", request)["status"], "running")
            engine.assert_called_once()
            self.assertEqual(backend.journal.endpoint_identity(), {"endpoint": endpoint, "daemon_id": daemon})
            envelope = {"message_id": "m", "sequence": 2, "payload": {"type": "measurement_started",
                        "measurement_id": "measurement", "decisions": ["d"], "context": None}}
            expected = {"message_id": "m", "sequence": 2, "phase": "sent"}
            self.assertEqual(backend.deliver_input("original", envelope), expected)
            self.assertEqual(backend.poll_output("original"), [])
            self.assertEqual(len(observed), 11)
            self.assertEqual(reader.inspect_container.call_count, 5)
            self.assertEqual(reader.inspect_image.call_count, 4)
            native["HostConfig"]["Privileged"] = True
            with self.assertRaisesRegex(SubmissionConflict, "isolation profile"):
                backend.poll_output("original")
            self.assertEqual(len(observed), 11)
            native["HostConfig"]["Privileged"] = False
            daemon = "another-daemon"
            with self.assertRaisesRegex(SubmissionConflict, "daemon changed"):
                backend.poll_output("original")
            self.assertEqual(observed[11:], [["info", "--format"]])
            daemon = "original-daemon"
            reader.inspect_image.side_effect = DockerEngineAuthorityError("changed on reconnect")
            with self.assertRaises(DockerEngineAuthorityError):
                backend.poll_output("original")
            self.assertEqual(len(observed), 12)

    def test_native_pre_dispatch_authority_loss_keeps_candidate_intent_unsent(self):
        backend = CandidateDockerBackend(**{**self.backend.config, "state_dir": str(self.root / "native"),
                                           "native_engine_reads": True})
        with patch.object(backend, "_connect"):
            request = backend.prepare(self.value, [])["request"]
        backend._endpoint = "unix:///saved.sock"
        with (patch.object(backend, "_connect"),
              patch.object(backend, "_verify_cli_effect", side_effect=OSError("authority unavailable")),
              patch("optpilot.candidate_runtime.run_process") as process):
            first = backend.submit("original", request)
        process.assert_not_called()
        self.assertTrue(first["uncertainty"])
        self.assertEqual(backend.journal.read("original")["phase"], "staged")

    def test_limits_and_wrong_program_options_or_start_fail_before_create(self):
        with patch.object(self.backend, "_connect", return_value={}), patch.object(self.backend, "_command") as command:
            self.assertFalse(self.backend.prepare(self.value, [{"meter": "wall_time_seconds", "deadline": 1, "enforcement": "hard"}])["ready"])
            for changed in ({"options": 0}, {"role": "procedure"}):
                value = deepcopy(self.value)
                value["start"]["payload"].update(changed)
                self.assertFalse(self.backend.prepare(value, [])["ready"])
            self.assertFalse(self.backend.prepare({**self.value, "sdk": self.program["source"]}, [])["ready"])
        command.assert_not_called()

    def enable_count(self):
        self.backend = CandidateDockerBackend(self.root / "counted-backend", resource_store=self.store,
                                             image_id=IMAGE, meter_execution_count=True)

    def counted_native(self, request, status="created", started="0001-01-01T00:00:00Z"):
        backend = self.backend
        directory = backend._jobs / backend._name("original")
        leaves = ("source", "runtime", "sdk", "resources")
        return {"Id": "native", "Image": IMAGE, "State": {"Status": status, "StartedAt": started},
                "Created": "2026-01-01T00:00:00Z", "RestartCount": 0,
                "Mounts": [{"Type": "bind", "RW": False, "Destination": "/optpilot/" + leaf,
                            "Source": str(directory / leaf)} for leaf in leaves],
                "Config": {"Labels": {"optpilot.candidate": backend.backend_id,
                                      "optpilot.request": request_digest(request)}, "User": "0:0",
                           "Entrypoint": ["/usr/local/bin/python3"], "Cmd": ["-I", "-B", "/optpilot/runtime/guardian.py"],
                           "WorkingDir": "/optpilot/runtime", "Healthcheck": {"Test": ["NONE"]}},
                "HostConfig": {"ReadonlyRootfs": True, "NetworkMode": "none", "CapDrop": ["ALL"],
                               "CapAdd": ["SETUID", "SETGID", "KILL"], "SecurityOpt": ["no-new-privileges"],
                               "Memory": 268435456, "NanoCpus": 1000000000, "PidsLimit": 64, "IpcMode": "private",
                               "Tmpfs": backend._tmpfs({"request": request}), "RestartPolicy": {"Name": "no"},
                               "LogConfig": {"Type": "none"}, "Mounts": [{"BindOptions": {"NonRecursive": True}}] * 4}}

    def test_execution_count_is_explicit_and_prepares_only_count_limits(self):
        hard = {"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": "hard"}
        admission = {**hard, "enforcement": "admission", "limit": 2}
        self.assertNotIn(EXECUTION_COUNT_METER, self.backend.describe()["meters"])
        with patch.object(self.backend, "_connect") as connect:
            self.assertFalse(self.backend.prepare(self.value, [hard])["ready"])
            connect.assert_not_called()
        self.enable_count()
        self.assertEqual(self.backend.describe()["meters"][EXECUTION_COUNT_METER],
                         {"unit": "executions", "enforcement": ["admission", "hard"]})
        self.assertIs(self.backend.binding(self.store)["config"]["meter_execution_count"], True)
        with patch.object(self.backend, "_connect") as connect:
            baseline = self.backend.prepare(self.value, [])
            self.assertEqual(baseline["estimates"], {EXECUTION_COUNT_METER: 1})
            self.assertNotIn("execution_count_limits", baseline["request"])
            prepared = self.backend.prepare(self.value, [hard, admission])
            self.assertTrue(prepared["ready"], prepared)
            self.assertEqual(prepared["request"]["execution_count_limits"], {"hard": 1, "admission": 2})
            self.assertEqual(self.backend._request(prepared["request"]), prepared["request"])
            connect.reset_mock()
            for limits in ([hard, hard], [{**hard, "limit": 0.5}], [{**hard, "limit": True}],
                           [{**hard, "limit": float("inf")}], [{**hard, "meter": "unknown"}],
                           [{"meter": "wall_time_seconds", "deadline": 10, "enforcement": "admission"}],
                           [{"meter": "wall_time_seconds", "deadline": 10, "enforcement": "hard"}]):
                with self.subTest(limits=limits):
                    self.assertFalse(self.backend.prepare(self.value, limits)["ready"])
            connect.assert_not_called()
        with self.assertRaises(SubmissionConflict):
            CandidateDockerBackend(self.backend.directory, resource_store=self.store, image_id=IMAGE)

    def test_counted_original_start_survives_lost_receipt_and_rejects_restart(self):
        self.enable_count()
        request = self.ready()
        native = self.counted_native(request)
        started = "2026-01-01T00:00:01.123456789Z"
        running = self.counted_native(request, "running", started)
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_json_command", return_value=[native]), \
             patch.object(self.backend, "_command", side_effect=[SimpleNamespace(returncode=0), TimeoutError()]) as command:
            self.assertTrue(self.backend.submit("original", request)["uncertainty"])
            self.assertEqual([call.args[0][:2] for call in command.call_args_list], [["container", "create"], ["container", "start"]])
        self.assertIsNone(self.backend.budget_usage("original", "native"))
        # The first verified running read may itself lose a guardian reply.
        reopened = CandidateDockerBackend(**self.backend.config)
        with patch.object(reopened, "_connect"), patch.object(reopened, "_json_command", return_value=[running]), \
             patch.object(reopened, "_rpc", side_effect=OSError("lost output")):
            with self.assertRaises(OSError):
                reopened.poll_output("original")
        self.assertEqual(reopened.journal.read("original")["engine_started_at"], started)
        self.assertIsNone(reopened.budget_usage("original", "native"))
        # Either native restart evidence or a changed date blocks adoption.
        for changed in ({**running, "RestartCount": 1}, {**running, "RestartCount": False},
                        {**running, "State": {"Status": "running", "StartedAt": "2026-01-01T00:00:02Z"}},
                        self.counted_native(request, "created", started)):
            with patch.object(reopened, "_connect"), patch.object(reopened, "_json_command", return_value=[changed]), \
                 patch.object(reopened, "_rpc") as rpc:
                with self.assertRaises(SubmissionConflict):
                    reopened.inspect("original")
                rpc.assert_not_called()
        terminal = {"status": "succeeded", "uncertainty": False, "ended_at": 1767225603,
                    "sandbox_empty": True, "result": {"exit_code": 0, "stderr": "", "stderr_bytes": 0,
                    "stderr_truncated": False, "protocol_error": None, "cancelled": False}}
        with patch.object(reopened, "_connect"), patch.object(reopened, "_json_command", return_value=[running]), \
             patch.object(reopened, "_rpc", return_value=terminal) as rpc, patch.object(reopened, "_command") as command:
            for malformed in (None, {"exit_code": 0}):
                rpc.return_value = {**terminal, "result": malformed}
                self.assertTrue(reopened.inspect("original", "native")["uncertainty"])
                self.assertIsNone(reopened.budget_usage("original", "native"))
            rpc.return_value = terminal
            state = reopened.inspect("original", "native")
            result = reopened._observed_result("original", state)
            command.assert_not_called()
        count = reopened.budget_usage("original", "native")
        self.assertEqual(result["status"], "available")
        self.assertEqual(count, [item for item in result["usage"] if item["meter"] == EXECUTION_COUNT_METER])
        self.assertEqual([item["amount"] for item in count], [1])
        cold = CandidateDockerBackend(**self.backend.config)
        with patch.object(cold, "_connect") as connect:
            self.assertEqual(cold.budget_usage("original", "native"), count)
            with self.assertRaises(SubmissionConflict):
                cold.budget_usage("original", "another")
            connect.assert_not_called()

    def test_count_zero_for_precreate_tombstone_only_and_missing_start_is_uncertain(self):
        self.enable_count()
        request = self.ready()
        with patch.object(self.backend, "_connect") as connect:
            tombstone = self.backend.cancel_submission("cancelled", request)
            self.assertEqual(tombstone["status"], "cancelled")
            self.assertEqual(self.backend.budget_usage("cancelled"), [])
            self.assertEqual(self.backend.submit("cancelled", request), tombstone)
            self.assertIsNone(self.backend.budget_usage("missing"))
            connect.assert_not_called()
        reopened = CandidateDockerBackend(**self.backend.config)
        self.assertEqual(reopened.budget_usage("cancelled"), [])
        native = self.counted_native(request, "running")
        with reopened.journal.lock("original"):
            reopened.journal.admit("original", request, {"name": reopened._name("original"), "container_id": "native",
                "phase": "start_intent", "stage": None, "engine_started_at": None, "result": None,
                "status": {"status": "submitted", "uncertainty": True, "native": None}})
        with patch.object(reopened, "_connect"), patch.object(reopened, "_json_command", return_value=[native]), \
             patch.object(reopened, "_rpc") as rpc:
            self.assertTrue(reopened.inspect("original")["uncertainty"])
            self.assertIsNone(reopened.budget_usage("original"))
            rpc.assert_not_called()

    def test_fixed_binding_reopen_and_sdk_version_are_explicit(self):
        prepared = self.ready()
        reopened = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
        self.assertEqual(reopened.backend_id, self.backend.backend_id)
        self.assertEqual(reopened._request(prepared), prepared)
        self.assertEqual(prepared["input"]["program"], self.program)
        self.assertEqual(prepared["input"]["sdk"], self.value["sdk"])
        with self.assertRaises(ValueError):
            CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE, timeout_seconds=2)

    def test_background_startup_validates_options_and_keeps_original_role(self):
        self.value["start"]["payload"]["role"] = "background"
        request = self.ready()
        self.assertEqual(self.backend._request(request), request)
        self.backend.journal.admit("background-original", request, {"container_id": "native"})
        mismatched = deepcopy(self.value["start"])
        mismatched["payload"]["role"] = "candidate"
        with patch.object(self.backend, "_rpc") as rpc, self.assertRaisesRegex(ValueError, "startup is immutable"):
            self.backend.deliver_input("background-original", mismatched)
        rpc.assert_not_called()
        changed = deepcopy(request)
        changed["input"]["start"]["payload"]["options"] = 0
        with self.assertRaises(ValidationError):
            self.backend._request(changed)

    def test_lost_create_response_never_reissues_create_or_starts_unknown_container(self):
        request = self.ready()
        with patch.object(self.backend, "_connect", return_value={}), patch.object(self.backend, "_command", side_effect=TimeoutError) as command:
            first = self.backend.submit("original", request)
            self.assertTrue(first["uncertainty"])
            self.assertIsNone(self.backend._observed_result("original", first))
            self.assertEqual(self.backend.journal.read("original")["phase"], "create_intent")
            second = self.backend.submit("original", request)
            self.assertTrue(second["uncertainty"])
            self.assertIsNone(self.backend._observed_result("original", second))
        commands = [call.args[0] for call in command.call_args_list]
        self.assertEqual(sum(item[:2] == ["container", "create"] for item in commands), 1)
        self.assertFalse(any(item[:2] == ["container", "start"] for item in commands))

    def test_result_for_exact_observation_reads_journal_without_another_native_query(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"name": "native", "container_id": "native",
            "phase": "start_intent", "result": None,
            "status": {"status": "running", "uncertainty": False, "native": None}})
        native = {"Id": "native", "State": {"Status": "running"}}
        guardian = {"status": "running", "uncertainty": False, "received_sequence": 1}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container", return_value=native) as inspect, \
             patch.object(self.backend, "_rpc", return_value=guardian) as rpc:
            state = self.backend.inspect("original")
            result = self.backend._observed_result("original", state)
            self.assertEqual(result["status"], "pending")
            inspect.assert_called_once()
            rpc.assert_called_once()
        for changed in (
            {**state, "backend_execution_id": "another"},
            {**state, "native": {**state["native"], "guardian": {**guardian, "received_sequence": 2}}},
            {**state, "native": {**state["native"], "guardian": {**guardian, "received_sequence": True}}},
        ):
            with self.subTest(changed=changed):
                self.assertIsNone(self.backend._observed_result("original", changed))
        self.assertIsNone(self.backend._observed_result("missing", state))

    def test_combined_read_checks_original_request_identity_and_strict_sequence(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"name": "native", "container_id": "native",
            "phase": "start_intent", "engine_started_at": "fixed-start", "result": None,
            "status": {"status": "running", "uncertainty": False, "native": None}})
        native = {"Id": "native", "State": {"Status": "running"}}
        running = {"status": "running", "uncertainty": False}
        envelopes = [{"message_id": "output-" + str(sequence), "sequence": sequence,
                      "payload": {"type": "resume", "after_sequence": 0}} for sequence in (1, 2, 3)]
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container", return_value=native), \
             patch.object(self.backend, "_rpc", return_value={"state": running, "page": [envelopes[0], envelopes[2]]}) as rpc:
            with self.assertRaisesRegex(SubmissionConflict, "native identity"):
                self.backend._inspect_and_poll("original", request, "different", after_sequence=0, limit=100)
            modified = deepcopy(request)
            modified["input"]["start"]["payload"]["program_run_id"] = "different"
            with self.assertRaisesRegex(SubmissionConflict, "prepared request differs"):
                self.backend._inspect_and_poll("original", modified, "native", after_sequence=0, limit=100)
            rpc.assert_not_called()
            with self.assertRaisesRegex(ValueError, "saved sequence"):
                self.backend._inspect_and_poll("original", request, "native", after_sequence=0, limit=100)
            self.assertEqual(self.backend.channel.outputs("original", 0, 100), envelopes[:1])
            rpc.return_value = {"state": running, "page": envelopes[1:]}
            state, page = self.backend._inspect_and_poll("original", request, "native", after_sequence=0, limit=100)
            self.assertEqual(state["status"], "running")
            self.assertEqual(page, envelopes)
            self.assertEqual(rpc.call_args.args[2]["after_sequence"], 1)

    def test_guardian_combined_page_is_bounded_and_does_not_replace_terminal_drain(self):
        path = Path(sys.modules[CandidateDockerBackend.__module__].__file__).with_name("_candidate_guardian.py")
        spec = importlib.util.spec_from_file_location("candidate_guardian_combined_test", path)
        guardian = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"candidate_protocol": candidate_protocol}), patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(guardian)
        guardian.CONTROL = self.root / "guardian"
        guardian.CONTROL.mkdir()
        spool = guardian.Spool({"start": self.value["start"], **self.backend.caps})
        outputs = [{"message_id": str(sequence) + "m" * 800000, "sequence": sequence,
                    "payload": {"type": "resume", "after_sequence": 0}} for sequence in (1, 2, 3)]
        for frame in outputs:
            spool.put("inbound", frame)
        with self.assertRaisesRegex(ValueError, "Invalid poll bounds"):
            spool.inspect_poll(True, 100)
        self.assertIsNone(spool.inspect_poll(0, 100)["page"])
        running = spool.state(status="running", started_at=1)
        observation = spool.inspect_poll(0, 100)
        self.assertEqual(observation, {"state": running, "page": outputs[:2]})
        self.assertLess(len(encode_json({"ok": True, "value": observation}, max_bytes=guardian.RPC_MAX)), guardian.RPC_MAX)
        self.assertEqual(spool.inspect_poll(2, 100)["page"], outputs[2:])
        self.assertEqual(spool.inspect_poll(3, 100)["page"], [])
        spool.state(uncertainty=True)
        self.assertIsNone(spool.inspect_poll(0, 100)["page"])
        terminal = spool.state(status="succeeded", uncertainty=False, ended_at=2, sandbox_empty=True)
        self.assertEqual(spool.inspect_poll(0, 100), {"state": terminal, "page": None})
        self.assertEqual(spool.poll(0, 100), outputs[:2])
        self.assertEqual(spool.poll(2, 100), outputs[2:])
        self.assertEqual(spool.poll(3, 100), [])

    def test_observed_result_rechecks_reopened_journal_and_rejects_matching_uncertainty(self):
        request = self.ready()
        state = {"backend_execution_id": "native", "status": "running", "uncertainty": False,
                 "native": {"guardian": {"status": "running", "uncertainty": False}}}
        self.backend.journal.admit("original", request, {"status": state, "result": None})
        reopened = CandidateDockerBackend(**self.backend.config)
        with reopened.journal.lock("original"):
            job = reopened.journal.read("original")
            job["status"] = {**state, "uncertainty": True}
            reopened.journal.save("original", job)
        self.assertIsNone(self.backend._observed_result("original", state))
        self.assertIsNone(self.backend._observed_result("original", job["status"]))
        with reopened.journal.lock("original"):
            value = {"exit_code": 0, "stderr": "", "stderr_bytes": 0, "stderr_truncated": False,
                     "protocol_error": None, "cancelled": False}
            job["status"] = {**state, "status": "succeeded", "native": {"guardian": {
                "status": "succeeded", "uncertainty": False, "ended_at": 10, "sandbox_empty": True, "result": value}}}
            job["result"] = {"status": "available", "value": value, "usage": [], "issues": []}
            reopened.journal.save("original", job)
        self.assertIsNone(self.backend._observed_result("original", state))
        result = self.backend._observed_result("original", job["status"])
        self.assertEqual(result, job["result"])
        result["value"]["exit_code"] = 99
        self.assertEqual(self.backend.journal.read("original")["result"]["value"]["exit_code"], 0)

    def test_reusing_observed_result_does_not_bypass_next_native_result_conflict(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"name": "native", "container_id": "native",
            "phase": "start_intent", "result": None,
            "status": {"status": "running", "uncertainty": False, "native": None}})
        native = {"Id": "native", "State": {"Status": "running"}, "Created": "1970-01-01T00:00:00Z"}
        guardian = {"status": "succeeded", "uncertainty": False, "ended_at": 10, "sandbox_empty": True,
            "result": {"exit_code": 0, "stderr": "", "stderr_bytes": 0, "stderr_truncated": False,
                       "protocol_error": None, "cancelled": False}}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container", return_value=native), \
             patch.object(self.backend, "_rpc", return_value=guardian) as rpc:
            state = self.backend.inspect("original")
            original = self.backend._observed_result("original", state)
            self.assertEqual(original["status"], "available")
            changed = deepcopy(guardian)
            changed["result"]["exit_code"] = 1
            rpc.return_value = changed
            with self.assertRaisesRegex(ValueError, "Confirmed Candidate result changed"):
                self.backend.inspect("original")
            self.assertEqual(rpc.call_count, 2)
        self.assertEqual(self.backend.journal.read("original")["result"], original)

    def test_outbound_identity_is_durable_before_lost_delivery_and_no_automatic_replay(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"name": "native", "container_id": "native", "phase": "start_intent",
            "status": {"status": "running", "uncertainty": False, "native": None}, "result": None})
        envelope = {"message_id": "m", "sequence": 2, "payload": {"type": "measurement_started", "measurement_id": "measurement",
                                                                        "decisions": ["d"], "context": None}}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container"), patch.object(self.backend, "_rpc", side_effect=OSError):
            with self.assertRaises(OSError):
                self.backend.deliver_input("original", envelope)
        with self.backend.channel.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE message_id='m'").fetchone()[0], 1)
        changed = deepcopy(envelope)
        changed["payload"]["context"] = 0
        with patch.object(self.backend, "_rpc") as rpc, self.assertRaises(ValueError):
            self.backend.deliver_input("original", changed)
        rpc.assert_not_called()
        reopened = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
        reopened._rpc = Mock()
        # Reopening only reconstructs provider authority; it makes no native RPC.
        reopened._rpc.assert_not_called()

    def test_channel_history_loss_cannot_start_a_fresh_provider_for_existing_job(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"container_id": None})
        self.backend.channel.path.unlink()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)

    def test_replay_intent_survives_lost_receipt_and_reopen_without_normal_delivery(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"container_id": "native"})
        envelope = self.value["start"]
        replay_id = candidate_replay_id("resume-journal", envelope["message_id"])
        self.assertEqual(replay_id, candidate_replay_id("resume-journal", envelope["message_id"]))
        self.assertNotEqual(replay_id, candidate_replay_id("other-journal", envelope["message_id"]))
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container"), \
             patch.object(self.backend, "_rpc", side_effect=OSError("lost reply")):
            with self.assertRaises(OSError):
                self.backend.replay_input("original", envelope, replay_id=replay_id)
        with self.backend.channel.database() as db:
            row = db.execute("SELECT * FROM replays").fetchone()
            self.assertEqual(decode_json(row["frame"]), envelope)
            self.assertIsNone(row["receipt"])
        reopened = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
        sent = {"replay_id": replay_id, "message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "sent"}
        with patch.object(reopened, "_connect"), patch.object(reopened, "_inspect_container"), \
             patch.object(reopened, "_rpc", return_value=sent) as rpc:
            self.assertEqual(reopened.replay_input("original", envelope, replay_id=replay_id), sent)
            self.assertEqual(reopened.replay_input("original", envelope, replay_id=replay_id), sent)
        self.assertEqual([call.args[1:] for call in rpc.call_args_list], [("replay", {"replay_id": replay_id, "envelope": envelope})])
        with reopened.channel.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replays").fetchone()[0], 1)
            self.assertEqual(decode_json(db.execute("SELECT receipt FROM replays").fetchone()[0]), sent)

    def test_old_or_mismatched_receipt_never_confirms_private_attempt(self):
        self.backend.journal.admit("original", self.ready(), {"container_id": "native"})
        envelope = self.value["start"]
        ordinary = {"message_id": "start", "sequence": 1, "phase": "sent"}
        for invalid in (None, ordinary, {**ordinary, "replay_id": "other"},
                        {**ordinary, "replay_id": "attempt", "sequence": True},
                        {**ordinary, "replay_id": "attempt", "extra": 1}):
            with self.subTest(receipt=invalid), patch.object(self.backend, "_connect"), \
                 patch.object(self.backend, "_inspect_container"), patch.object(self.backend, "_rpc", return_value=invalid):
                with self.assertRaisesRegex(ValueError, "replay receipt"):
                    self.backend.replay_input("original", envelope, replay_id="attempt")
        with self.backend.channel.database() as db:
            self.assertIsNone(db.execute("SELECT receipt FROM replays").fetchone()[0])

    def test_replay_identity_conflict_and_capacity_fail_before_native_io(self):
        self.backend.journal.admit("original", self.ready(), {"container_id": "native"})
        envelope = self.value["start"]
        self.backend.channel.save_replay("original", "attempt", envelope)
        other = {"message_id": "other", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        with patch.object(self.backend, "_rpc") as rpc, patch.object(self.backend, "_connect") as connect:
            with self.assertRaisesRegex(ValueError, "another original"):
                self.backend.replay_input("original", other, replay_id="attempt")
            self.backend.channel.caps["max_messages"] = 2  # original plus the first replay
            with self.assertRaisesRegex(ValueError, "capacity"):
                self.backend.replay_input("original", envelope, replay_id="extra")
            rpc.assert_not_called()
            connect.assert_not_called()

    def test_legal_large_message_identity_has_bounded_replay_receipt_room(self):
        self.backend.journal.admit("original", self.ready(), {"container_id": "native"})
        envelope = {"message_id": "m" * 1048200, "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        receipt = {"replay_id": "r" * 512, "message_id": envelope["message_id"], "sequence": 2, "phase": "sent"}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container"), \
             patch.object(self.backend, "_rpc", return_value=receipt):
            self.assertEqual(self.backend.replay_input("original", envelope, replay_id=receipt["replay_id"]), receipt)
            self.assertEqual(self.backend.replay_input("original", envelope, replay_id=receipt["replay_id"]), receipt)
        with self.backend.channel.database() as db:
            size = db.execute("SELECT length(receipt) FROM replays").fetchone()[0]
        self.assertGreater(size, 1048576)
        self.assertLess(size, 2 * 1048576)

    def _assert_rejected_intent_preserves_unpolled_output(self, *, replay):
        self.backend = CandidateDockerBackend(self.root / "bounded-backend", resource_store=self.store,
                                             image_id=IMAGE, max_messages=3)
        request = self.ready()
        self.backend.journal.admit("original", request, {"container_id": "native", "phase": "start_intent"})
        self.backend.channel.save("original", "outbound", self.value["start"])
        path = Path(sys.modules[CandidateDockerBackend.__module__].__file__).with_name("_candidate_guardian.py")
        spec = importlib.util.spec_from_file_location("candidate_guardian_capacity_test", path)
        guardian = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"candidate_protocol": candidate_protocol}), patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(guardian)
        guardian.CONTROL = self.root / "guardian"
        guardian.CONTROL.mkdir()
        spool = guardian.Spool({"start": self.value["start"], **self.backend.caps})
        outputs = [{"message_id": "out-" + str(sequence), "sequence": sequence,
                    "payload": {"type": "resume", "after_sequence": 0}} for sequence in (1, 2)]
        for envelope in outputs:
            spool.put("inbound", envelope)

        def rpc(job, method, params):
            if method == "replay":
                return spool.replay(params["replay_id"], params["envelope"])
            if method == "deliver":
                return spool.put("outbound", params)
            return spool.poll(params["after_sequence"], params["limit"])

        envelope = self.value["start"] if replay else {"message_id": "error", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        for retry in (False, True):
            provider = CandidateDockerBackend(**self.backend.config) if retry else self.backend
            with patch.object(provider, "_connect"), patch.object(provider, "_inspect_container"), \
                 patch.object(provider, "_rpc", side_effect=rpc):
                with self.assertRaisesRegex(ValueError, "capacity"):
                    if replay:
                        provider.replay_input("original", envelope, replay_id="attempt")
                    else:
                        provider.deliver_input("original", envelope)
        spool.state(status="succeeded", ended_at=1, sandbox_empty=True)
        recovered = CandidateDockerBackend(**self.backend.config)
        with patch.object(recovered, "_connect"), patch.object(recovered, "_inspect_container"), \
             patch.object(recovered, "_rpc", side_effect=rpc):
            self.assertEqual(recovered.poll_output("original"), outputs)
            self.assertEqual(recovered.poll_output("original", after_sequence=2), [])
        with recovered.channel.database() as db:
            table = "replays" if replay else "messages"
            column, identity = ("replay_id", "attempt") if replay else ("message_id", "error")
            rows = db.execute(f"SELECT receipt FROM {table} WHERE {column}=?", (identity,)).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0][0])

    def test_rejected_replay_does_not_block_terminal_output_after_reopen(self):
        self._assert_rejected_intent_preserves_unpolled_output(replay=True)

    def test_rejected_ordinary_delivery_does_not_block_terminal_output_after_reopen(self):
        self._assert_rejected_intent_preserves_unpolled_output(replay=False)

    def test_provider_recovery_budgets_separately_bound_counts_and_frame_bytes(self):
        outbound = {"message_id": "original", "sequence": 1, "payload": {
            "type": "measurement_started", "measurement_id": "measurement", "decisions": [], "context": "x" * 600}}
        frame_size = len(candidate_protocol.encode_json(outbound))
        inbound = {"message_id": "", "sequence": 1, "payload": {"type": "resume", "after_sequence": 0}}
        identity_size = frame_size - len(candidate_protocol.encode_json(inbound))
        for bound in ("count", "bytes"):
            with self.subTest(bound=bound):
                caps = {"max_line_bytes": 4096, "max_messages": 2 if bound == "count" else 10,
                        "max_journal_bytes": 65536 if bound == "count" else 2 * frame_size}
                journal = Journal(self.root / ("budgets-" + bound), {"test": bound})
                channel = ChannelStore(journal, caps)
                channel.save("original", "outbound", outbound)
                channel.save_replay("original", "attempt", outbound)
                for sequence in (1, 2):
                    channel.save("original", "inbound", {**inbound, "sequence": sequence,
                                                        "message_id": str(sequence) * identity_size})
                with self.assertRaisesRegex(ValueError, "capacity"):
                    channel.save("original", "inbound", {**inbound, "sequence": 3, "message_id": "3" * identity_size})
                with self.assertRaisesRegex(ValueError, "capacity"):
                    channel.save_replay("original", "extra", outbound)
                # Exact retry consumes neither budget, including after reopen.
                recovered = ChannelStore(journal, caps)
                recovered.save_replay("original", "attempt", outbound)
                with recovered.database() as db:
                    self.assertEqual(tuple(recovered._capacity(db, "original", "outbound")), (2, 2 * frame_size))
                    self.assertEqual(tuple(recovered._capacity(db, "original", "inbound")), (2, 2 * frame_size))

    def test_rejected_replay_admission_rolls_back_unseen_original(self):
        channel = self.backend.channel
        channel.caps["max_messages"] = 2
        channel.save("original", "outbound", self.value["start"])
        unseen = {"message_id": "unseen", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        with self.assertRaisesRegex(ValueError, "capacity"):
            channel.save_replay("original", "attempt", unseen)
        with channel.database() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT message_id FROM messages")], ["start"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replays").fetchone()[0], 0)

    def test_legacy_channel_backfills_separate_usage_without_changing_receipts(self):
        journal = Journal(self.root / "legacy-channel", {"test": "v3"})
        path = journal.directory / "channel.sqlite3"
        legacy_schema = replace(CHANNEL_SCHEMA, migrations=CHANNEL_SCHEMA.migrations[:3])
        encode = candidate_protocol.encode_json
        start = self.value["start"]
        inbound = {"message_id": "复核", "sequence": 1, "payload": {"type": "resume", "after_sequence": 0}}
        receipt = {"message_id": "start", "sequence": 1, "phase": "sent", "replay_id": "original-replay"}
        binding = encode({"backend_id": journal.identity, "config": journal.config})
        with closing(open_database(path, legacy_schema)) as db, db:
            db.execute("INSERT INTO provider VALUES (1,?,?)", (journal.identity, binding))
            db.executemany("INSERT INTO messages VALUES('original',?,?,?,?,NULL)", [
                ("outbound", "start", 1, encode(start)),
                ("inbound", "复核", 1, encode(inbound)),
            ])
            db.execute("INSERT INTO replays VALUES('original','original-replay','start',1,?,?)",
                       (encode(start), encode(receipt)))
        with self.assertRaisesRegex(ValueError, "deployment differs"):
            ChannelStore(SimpleNamespace(directory=journal.directory, identity="foreign", config=journal.config,
                                         database=journal.database), self.backend.caps)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)

        channel = ChannelStore(journal, self.backend.caps)
        self.assertEqual(channel.sent_receipt("original", start, replay_id="original-replay"), receipt)
        self.assertEqual(channel.outputs("original", 0, 2), [inbound])
        channel.save_replay("original", "original-replay", start)
        channel.save_replay("original", "fresh-replay", start)
        with channel.database() as db:
            self.assertEqual(tuple(channel._capacity(db, "original", "outbound")), (3, 3 * len(encode(start))))
            self.assertEqual(tuple(channel._capacity(db, "original", "inbound")), (1, len(encode(inbound))))

    def test_cancel_before_submit_is_durable_absence_proof_and_never_creates(self):
        request = self.ready()
        with patch.object(self.backend, "_command") as command:
            state = self.backend.cancel_submission("original", request)
            self.assertEqual((state["status"], state["uncertainty"]), ("cancelled", False))
            reopened = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
            self.assertEqual(reopened.submit("original", request), state)
            self.assertEqual(reopened.inspect("original"), state)
            result = reopened.submission_result("original")
            self.assertEqual(reopened._observed_result("original", state), result)
            self.assertEqual(result["status"], "available")
            self.assertIsNone(result["value"]["exit_code"])
            self.assertTrue(result["value"]["cancelled"])
            command.assert_not_called()
        changed = deepcopy(request)
        changed["input"]["program"]["command"] = ["other"]
        with self.assertRaises(ValueError):
            reopened.cancel_submission("original", changed)

    def test_cancel_existing_create_intent_keeps_uncertainty_and_never_starts(self):
        request = self.ready()
        self.backend.journal.admit("original", request, {"name": "native", "container_id": None,
            "phase": "create_intent", "stage": None, "engine_started_at": None, "result": None,
            "status": {"status": "submitted", "uncertainty": True, "native": None}})
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container", side_effect=OSError), \
             patch.object(self.backend, "_command") as command:
            self.assertTrue(self.backend.cancel_submission("original", request)["uncertainty"])
            self.assertTrue(self.backend.submit("original", request)["uncertainty"])
            command.assert_not_called()
        self.assertEqual(self.backend.journal.read("original")["phase"], "create_intent")

    def test_reopened_no_create_tombstone_polls_saved_channel_without_docker(self):
        request = self.ready()
        self.backend.cancel_submission("original", request)
        reopened = CandidateDockerBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE)
        with patch.object(reopened, "_connect") as connect, patch.object(reopened, "_command") as command, \
             patch.object(reopened, "_rpc") as rpc:
            self.assertEqual(reopened.poll_output("original"), [])
            self.assertEqual(reopened.poll_output("original", after_sequence=100, limit=1), [])
            with self.assertRaises(ValueError):
                reopened.poll_output("original", after_sequence=True)
            connect.assert_not_called()
            command.assert_not_called()
            rpc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
