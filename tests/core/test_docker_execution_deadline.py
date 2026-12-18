"""Qualified hard deadline preparation, fixed identity and conservative dispatch."""

import json
import os
import tempfile
import struct
from pathlib import Path
import unittest
from unittest.mock import patch

from optpilot._docker_execution_clock import _check_daemon_identity, native_clock_basis, terminal_deadline_evidence
from optpilot._docker_execution_resources import stage, staged_request_bytes
from optpilot._docker_execution_watchdog import arm
from optpilot._worker_process import ProcessOutput
from optpilot.docker_execution_backend import DockerExecutionBackend, SubmissionConflict
from optpilot.definition_resources import freeze_directory
from tests.core.test_docker_execution_backend import IMAGE


CLOCK = {"kind": "linux-kernel-realtime.v1", "boot_id": "12345678-1234-1234-1234-123456789abc", "time_namespace": 42}


@unittest.skipUnless(os.name == "posix", "POSIX backend authority required")
class HardDeadlineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "main.py").write_text("print('null')\n")
        self.input = {"source": freeze_directory(self.store, source), "command": ["python3", "main.py"],
                      "stdin": None, "resources": []}
        self.addCleanup(self.writable)
        self.backend = DockerExecutionBackend(self.root / "hard", resource_store=self.store, image_id=IMAGE,
                                              hard_wall_time=True, meter_execution_count=True)

    def writable(self):
        for directory, _, _ in os.walk(self.root):
            os.chmod(directory, 0o755)

    def prepared(self, limits):
        with patch.object(self.backend, "_connect"):
            prepared = self.backend.prepare(self.input, limits)
        self.assertTrue(prepared["ready"], prepared)
        return prepared

    def hard_request(self):
        limits = [{"meter": "wall_time_seconds", "deadline": 120, "enforcement": "hard"},
                  {"meter": "wall_time_seconds", "deadline": 110, "enforcement": "admission"}]
        with patch("optpilot.docker_execution_backend.time", return_value=100), \
                patch.object(self.backend, "_qualified_hard_clock_basis", return_value=CLOCK):
            return self.prepared(limits)["request"]

    def test_deadlines_and_kernel_basis_are_fixed_in_staged_guardian_input(self):
        request = self.hard_request()
        self.assertEqual(request["deadline"], 110)
        self.assertEqual(request["hard_deadline"], 120)
        self.assertEqual(request["hard_clock"], CLOCK)
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=CLOCK):
            self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        target = self.backend._jobs / self.backend._name("fixed")
        stage(target, request, self.store, self.backend.worker)
        native = json.loads((target / "runtime/request.json").read_text())
        self.assertEqual((target / "runtime/_docker_execution_watchdog.py").read_bytes(), self.backend.watchdog)
        self.assertEqual(native["hard_deadline"], 120)
        self.assertEqual(native["hard_clock"], CLOCK)
        self.assertNotIn("deadline", native)  # admission never becomes an execution cutoff
        self.assertIn("--restart", self.backend._create(self.backend._name("fixed"), request))
        with self.assertRaises(SubmissionConflict):
            DockerExecutionBackend(self.backend.directory, resource_store=self.store, image_id=IMAGE)

    def test_unqualified_clock_is_not_advertised_or_prepared(self):
        limits = [{"meter": "wall_time_seconds", "deadline": 120, "enforcement": "hard"}]
        with patch.object(self.backend, "_qualified_hard_clock_basis", side_effect=ValueError("Clock proof unavailable")), \
                patch.object(self.backend, "_connect"), patch("optpilot.docker_execution_backend.time", return_value=100):
            self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
            self.assertEqual(self.backend.prepare(self.input, limits)["issues"], ["Clock proof unavailable"])

    def test_native_hard_request_cannot_omit_the_worker_gate(self):
        self.backend = DockerExecutionBackend(self.root / "native", resource_store=self.store, image_id=IMAGE,
                                              hard_wall_time=True, native_engine_reads=True)
        request = self.hard_request()
        self.assertEqual(request["host_guard"], "pid1-usr1.v1")
        self.assertEqual(json.loads(staged_request_bytes(request))["host_guard"], "pid1-usr1.v1")
        self.assertNotIn("host_guard", self.prepared([])["request"])
        request.pop("host_guard")
        from jsonschema import ValidationError
        with self.assertRaises(ValidationError):
            self.backend.submit("missing-gate", request)
        self.assertIsNone(self.backend.journal.read("missing-gate"))

    def test_hard_cutoff_reserves_namespace_teardown_time_and_rejects_replay(self):
        request = self.hard_request()
        request.pop("deadline")
        with patch("optpilot.docker_execution_backend.time", return_value=118), patch.object(self.backend, "_connect") as connect, \
                patch.object(self.backend, "_qualified_hard_clock_basis", return_value=CLOCK):
            state = self.backend.submit("expired-hard", request)
            self.assertEqual(state["status"], "rejected")
            self.assertEqual(state["native"]["deadline"], 120)
            self.assertEqual(state["native"]["enforcement"], "hard")
            connect.assert_not_called()
        reopened = DockerExecutionBackend(self.backend.directory, **{key: value for key, value in self.backend.config.items() if key != "state_dir"})
        with patch.object(reopened, "_qualified_hard_clock_basis", return_value=CLOCK):
            self.assertEqual(reopened.submit("expired-hard", request), state)
            with self.assertRaises(SubmissionConflict):
                reopened.submit("expired-hard", {**request, "hard_deadline": 130})

    def test_new_clock_basis_cannot_dispatch_an_original_request(self):
        request = self.hard_request()
        with patch("optpilot.docker_execution_backend.time", return_value=100), \
                patch.object(self.backend, "_connect"), patch.object(self.backend, "_command") as command, \
                patch.object(self.backend, "_qualified_hard_clock_basis", return_value={**CLOCK, "time_namespace": 43}):
            with self.assertRaisesRegex(SubmissionConflict, "clock basis"):
                self.backend.submit("clock-changed", request)
            command.assert_not_called()
        self.assertIsNone(self.backend.journal.read("clock-changed"))

    def test_matching_daemon_name_outside_system_install_is_not_authority(self):
        (self.root / "dockerd").touch(mode=0o555)
        (self.root / "exe").symlink_to(self.root / "dockerd")
        with self.assertRaisesRegex(ValueError, "system-installed dockerd"):
            _check_daemon_identity(self.root, 0)

    def test_guardian_refuses_to_arm_outside_pid_one_or_on_another_boot(self):
        with patch("optpilot._docker_execution_watchdog.sys.platform", "linux"), \
                patch("optpilot._docker_execution_watchdog.os.geteuid", return_value=0), \
                patch("optpilot._docker_execution_watchdog._install_exit_handler") as install:
            with patch("optpilot._docker_execution_watchdog.os.getpid", return_value=2):
                with self.assertRaisesRegex(OSError, "private Linux PID 1"):
                    arm({"timeout_seconds": 1}, cleanup_seconds=2)
            with patch("optpilot._docker_execution_watchdog.os.getpid", return_value=1), \
                    patch.object(Path, "read_text", return_value="unknown-boot"):
                with self.assertRaisesRegex(OSError, "kernel clock proof"):
                    arm({"timeout_seconds": 1, "hard_clock": CLOCK, "hard_deadline": 42}, cleanup_seconds=2)
            install.assert_not_called()

    def terminal(self):
        return {"Id": "original", "Image": IMAGE, "Created": "1970-01-01T00:01:30Z", "RestartCount": 0,
                "State": {"Status": "exited", "Running": False, "Paused": False, "Restarting": False,
                          "Dead": False, "Pid": 0, "ExitCode": 0, "StartedAt": "1970-01-01T00:01:31Z",
                          "FinishedAt": "1970-01-01T00:02:00.000000001Z"}}

    def register_started_job(self):
        return self.backend.journal.admit("probe", self.hard_request(), {
            "phase": "start_intent", "container_id": "original", "name": "probe", "cancel_requested": False,
            "status": {"status": "running", "uncertainty": False, "native": {}}, "native": None, "result": None})

    def test_terminal_receipt_requires_ordered_utc_nanoseconds_without_restarts(self):
        native = self.terminal()
        self.assertFalse(terminal_deadline_evidence(native, 120)["on_time"])
        self.assertTrue(terminal_deadline_evidence(native, 120.000000001)["on_time"])
        for changes in ({"FinishedAt": "1970-01-01T00:02:00"}, {"FinishedAt": "0001-01-01T00:00:00Z"},
                        {"StartedAt": "1970-01-01T00:01:29Z"}, {"StartedAt": "1970-01-01T00:02:01Z"},
                        {"Pid": 1}, {"Pid": False}, {"Running": True}, {"Paused": True}, {"ExitCode": False}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                terminal_deadline_evidence({**native, "State": {**native["State"], **changes}}, 120)
        with self.assertRaises(ValueError):
            terminal_deadline_evidence({**native, "RestartCount": 1}, 120)

    def test_missing_exit_evidence_stays_pending_then_late_zero_exit_cannot_succeed(self):
        self.register_started_job()
        native = self.terminal()
        finished = native["State"].pop("FinishedAt")
        value = {"exit_code": 0, "stdout": "", "stderr": "", "stdout_bytes": 0, "stderr_bytes": 0,
                 "stdout_truncated": False, "stderr_truncated": False, "timed_out": False,
                 "cancelled": False, "launch_error": None}
        raw = json.dumps({"value": value, "raw_stdout_base64": "", "raw_stderr_base64": ""}).encode()
        with patch.object(self.backend, "_inspect", return_value=native), patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, raw, b"", 0)) as logs:
            status = self.backend.inspect("probe")
            self.assertTrue(status["uncertainty"])
            self.assertIsNone(self.backend.budget_usage("probe"))
            self.assertEqual(self.backend.results("original")["status"], "pending")
            logs.assert_not_called()
            native["State"]["FinishedAt"] = finished
            status = self.backend.inspect("probe")
            self.assertEqual(status["status"], "failed")
            self.assertFalse(status["native"]["hard_stop"]["on_time"])
            result = self.backend.results("original")
            self.assertEqual(result["status"], "incomplete")
            self.assertNotIn("value", result)
            self.assertEqual(self.backend.budget_usage("probe")[0]["amount"], 1)
            native["State"]["FinishedAt"] = "1970-01-01T00:01:59Z"
            self.assertTrue(self.backend.inspect("probe")["uncertainty"])
            self.assertEqual(self.backend.results("original"), result)

    def test_no_payload_after_native_exit_is_not_a_fabricated_timeout(self):
        self.register_started_job()
        native = self.terminal()
        native["State"].update(ExitCode=14, FinishedAt="1970-01-01T00:01:59Z")
        with patch.object(self.backend, "_inspect", return_value=native), patch.object(self.backend, "_connect"), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, b"", b"", 0)):
            status = self.backend.inspect("probe")
            self.assertEqual(status["status"], "failed")
            self.assertTrue(status["native"]["hard_stop"]["on_time"])
            result = self.backend.results("original")
            self.assertEqual(result["status"], "incomplete")
            self.assertIn("code 14", result["issues"][0])
            self.assertNotIn("value", result)

    def test_remote_vm_and_proxy_clocks_have_explicit_unsupported_reasons(self):
        with patch("optpilot._docker_execution_clock.sys.platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "VM clock synchronization is unverified"):
                native_clock_basis("unix:///docker.sock")
        with patch("optpilot._docker_execution_clock.sys.platform", "linux"):
            with self.assertRaisesRegex(ValueError, "remote clocks are unsupported"):
                native_clock_basis("tcp://daemon:2375")
            with self.assertRaisesRegex(ValueError, "clock proof is unavailable"):
                native_clock_basis("unix:///definitely-absent-docker.sock")
            with patch("optpilot._docker_execution_clock.socket.socket") as channel, \
                    patch("optpilot._docker_execution_clock.socket.SO_PEERCRED", 17, create=True), \
                    patch.object(Path, "read_text", return_value="docker-proxy"):
                channel.return_value.__enter__.return_value.getsockopt.return_value = struct.pack("3i", 1, 0, 0)
                with self.assertRaisesRegex(ValueError, "socket proxy cannot prove"):
                    native_clock_basis("unix:///proxy.sock")

    def test_invalid_or_unrepresentable_deadlines_never_contact_docker(self):
        hard = {"meter": "wall_time_seconds", "deadline": 120, "enforcement": "hard"}
        with patch.object(self.backend, "_connect") as connect, patch("optpilot.docker_execution_backend.time", return_value=100):
            for limits in ([hard, hard], [{**hard, "deadline": True}], [{**hard, "deadline": float("inf")}],
                           [{**hard, "deadline": 1e100}], [{**hard, "limit": 1}], [{**hard, "deadline": 101}]):
                with self.subTest(limits=limits):
                    self.assertFalse(self.backend.prepare(self.input, limits)["ready"])
            connect.assert_not_called()

    def test_native_clock_evidence_alone_never_advertises_prepares_or_submits_hard(self):
        request = self.hard_request()
        with patch.object(self.backend, "_hard_clock_basis", return_value=CLOCK), \
                patch.object(self.backend, "_connect"), patch.object(self.backend, "_command") as command, \
                patch("optpilot.docker_execution_backend.time", return_value=100):
            self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
            limits = [{"meter": "wall_time_seconds", "deadline": 120, "enforcement": "hard"}]
            prepared = self.backend.prepare(self.input, limits)
            self.assertFalse(prepared["ready"])
            self.assertIn("qualification is unavailable", prepared["issues"][0])
            with self.assertRaisesRegex(ValueError, "qualification is unavailable"):
                self.backend.submit("forged-hard-request", request)
            command.assert_not_called()
            self.assertIsNone(self.backend.journal.read("forged-hard-request"))
