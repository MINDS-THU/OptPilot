"""Automatic guard takeover must not duplicate release, stop or admission."""

from contextlib import nullcontext
from copy import deepcopy
import os
from types import SimpleNamespace
import time
import unittest
from unittest.mock import MagicMock, patch

from optpilot import _docker_execution_supervisor as supervisor
from optpilot._content_identity import request_digest
from optpilot._docker_execution_journal import SubmissionConflict
from tests.core import test_docker_execution_host_guard as fixture


class AutomaticGuardTests(unittest.TestCase):
    def setUp(self):
        demo = fixture.HostDeadlineGuardTests()
        demo.setUp()
        self.backend, self.reader = demo.backend, demo.reader
        self.job, self.offer, self.native = demo.job, demo.offer, demo.native
        self.job["cancel_requested"] = False
        self.job["request"]["host_guard"] = "pid1-usr1.v1"
        self.offer["request_digest"] = request_digest(self.job["request"])
        self.native["State"].update(Status="running", Paused=False)
        self.native["Config"]["Labels"]["optpilot.request"] = self.offer["request_digest"]
        self.job["native"] = deepcopy(self.native)
        self.backend.journal.endpoint_identity = MagicMock(return_value={"daemon_id": "original"})
        self.backend.journal.lock = lambda _: nullcontext()
        self.backend.journal.save = MagicMock()
        self.backend._command = MagicMock(return_value=SimpleNamespace(
            stdout=b"", stderr=b"optpilot.waiting-for-host.v1\n", returncode=0))
        terminal = deepcopy(self.native)
        terminal["State"].update(Status="exited", Running=False, Pid=0, ExitCode=137,
                                 FinishedAt="1970-01-01T00:01:59Z")
        self.reader.inspect_container.return_value = terminal
        self.armed = MagicMock()
        clock = patch.object(supervisor.time, "time_ns", return_value=115_000_000_000)
        self.now = clock.start()
        self.addCleanup(clock.stop)

        def signalled(identity, *, authorize):
            self.assertEqual(identity, self.offer["container_id"])
            self.assertTrue(authorize(self.native))
            self.now.return_value = 118_000_000_001
            return 204

        self.reader._release_verified.side_effect = signalled
        self.reader._stop_verified.side_effect = signalled

    def invoke(self, run):
        with patch.object(supervisor, "_run_guard", side_effect=run):
            return supervisor.supervise_one(self.backend, self.offer, armed=self.armed)

    def test_startup_crash_before_reservation_revalidates_and_releases_once(self):
        result = self.invoke(lambda *_: (92, b"", False))
        self.assertEqual(result["takeover"], "startup")
        self.assertTrue(result["terminal"])
        self.assertTrue(result["stop"]["on_time"])
        self.assertEqual(result["deadline"], self.offer["deadline"])
        self.reader._release_verified.assert_called_once()
        self.reader._stop_verified.assert_called_once()
        self.backend.journal.save.assert_called_once()
        self.assertIn("host_release_intent", self.job)

    def test_crash_before_ack_cannot_repeat_durable_intent(self):
        def crash(*_):
            self.job["host_release_intent"] = {**self.offer, "started_at": self.native["State"]["StartedAt"]}
            self.now.return_value = 118_000_000_001
            return 92, b"", False

        result = self.invoke(crash)
        self.assertEqual(result["takeover"], "stop_only")
        self.reader._release_verified.assert_not_called()
        self.reader._stop_verified.assert_called_once()

    def test_execution_crash_does_not_need_controller_or_journal(self):
        def crash(*_):
            self.backend.journal.read.side_effect = AssertionError("journal unavailable")
            self.backend._connect.side_effect = AssertionError("controller unavailable")
            self.now.return_value = 118_000_000_001
            return -9, b"A", False

        result = self.invoke(crash)
        self.assertEqual(result["takeover"], "stop_only")
        self.assertTrue(result["terminal"])
        self.reader._release_verified.assert_not_called()
        self.reader._stop_verified.assert_called_once()

    def test_stop_intent_survives_lost_receipt_without_another_stop(self):
        self.reader.inspect_container.return_value = self.native
        result = self.invoke(lambda *_: (-9, b"AS", False))
        self.assertFalse(result["terminal"])
        self.assertTrue(result["primary_stop_intent"])
        self.reader._stop_verified.assert_not_called()
        self.reader._release_verified.assert_not_called()

    def test_changed_daemon_or_pid_cannot_gain_fresh_release(self):
        def crash(*_):
            self.backend.journal.endpoint_identity.return_value = {"daemon_id": "other"}
            return -9, b"", False

        with self.assertRaisesRegex(SubmissionConflict, "authority changed"):
            self.invoke(crash)
        self.backend.journal.endpoint_identity.return_value = {"daemon_id": "original"}
        self.backend._inspect.side_effect = [self.native, {**self.native, "State": {**self.native["State"], "Pid": 99}}]
        with self.assertRaises(SubmissionConflict):
            self.invoke(lambda *_: (-9, b"", False))
        self.reader._release_verified.assert_not_called()
        self.reader._stop_verified.assert_not_called()

    def test_refusal_corrupt_evidence_and_success_cannot_be_retried_as_crashes(self):
        self.reader.inspect_container.return_value = self.native
        for code, markers in ((0, b""), (0, b"R"), (-9, b"!"), (-9, b"AA"),
                              (0, b"AD"), (0, b"ASD"), (0, b"ASR")):
            with self.subTest(markers=markers):
                self.assertFalse(self.invoke(lambda *_: (code, markers, False))["terminal"])
        self.reader._release_verified.assert_not_called()
        self.reader._stop_verified.assert_not_called()

    def test_late_supervision_cannot_supply_more_user_time(self):
        self.now.return_value = 118_000_000_001
        with patch.object(supervisor, "_run_guard") as start:
            result = supervisor.supervise_one(self.backend, self.offer, armed=self.armed)
            start.assert_not_called()
        self.assertEqual(result["takeover"], "stop_only")
        self.reader._release_verified.assert_not_called()
        self.reader._stop_verified.assert_called_once()

    def test_ungated_or_unknown_submission_never_spawns_another_guard(self):
        with patch.object(supervisor, "_run_guard") as start:
            self.job["request"].pop("host_guard")
            self.offer["request_digest"] = request_digest(self.job["request"])
            with self.assertRaisesRegex(SubmissionConflict, "gated execution"):
                supervisor.supervise_one(self.backend, self.offer, armed=self.armed)
            self.backend.journal.read.return_value = None
            with self.assertRaises(SubmissionConflict):
                supervisor.supervise_one(self.backend, self.offer, armed=self.armed)
            start.assert_not_called()
            self.armed.assert_not_called()


@unittest.skipUnless(os.name == "posix", "POSIX host guard process")
class StandbyProcessTests(unittest.TestCase):
    def test_stalled_child_is_reaped_and_milestones_survive(self):
        code = 'import os,time; os.write(1,b"A");time.sleep(20)'
        with patch.object(supervisor, "_CHILD", code):
            status, markers, expired = supervisor._run_guard(b"{}", time.time_ns() + 500_000_000)
        self.assertLess(status, 0)
        self.assertEqual(markers, b"A")
        self.assertTrue(expired)

    def test_repeated_waits_on_one_process_never_send_the_offer_again(self):
        code = 'import sys,time;time.sleep(.45);print(len(sys.stdin.buffer.read()),end="")'
        with patch.object(supervisor, "_CHILD", code):
            status, markers, expired = supervisor._run_guard(b"test-input", time.time_ns() + 4_000_000_000)
        self.assertEqual((status, markers, expired), (0, b"10", False))
