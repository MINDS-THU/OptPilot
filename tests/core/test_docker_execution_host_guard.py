"""No stop authority is inferred from a process name, tag or elapsed timer."""

from copy import deepcopy
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from optpilot._content_identity import request_digest
from optpilot._docker_execution_host_guard import _reserve_release, _verify_target, watch_one
from optpilot._docker_execution_journal import SubmissionConflict
from optpilot._native_docker_engine import DockerEngineStopNotDispatched, DockerEngineStopUnconfirmed, DockerEngineUnavailable


class HostDeadlineGuardTests(unittest.TestCase):
    def setUp(self):
        self.container = "a" * 64
        image = "sha256:" + "b" * 64
        request = {"backend_id": "deployment", "implementation": "frozen", "image_id": image,
                   "hard_deadline": 120}
        self.offer = {"submission": "original", "backend_id": "deployment", "container_id": self.container,
                      "request_digest": request_digest(request), "deadline": 120}
        self.native = {"Id": self.container, "Name": "/owned", "Image": image, "RestartCount": 0,
                       "Created": "1970-01-01T00:01:30Z", "Mounts": [],
                       "Config": {"Labels": {"optpilot.backend": "deployment", "optpilot.request": request_digest(request)}},
                       "HostConfig": {"RestartPolicy": {"Name": "no"}},
                       "State": {"Status": "paused", "Paused": True, "Running": True, "Restarting": False,
                                 "Pid": 33, "Dead": False, "StartedAt": "1970-01-01T00:01:31Z"}}
        self.job = {"phase": "start_intent", "name": "owned", "container_id": self.container, "request": request,
                    "native": deepcopy(self.native), "status": {"status": "running", "backend_execution_id": self.container,
                                                              "uncertainty": False}}
        self.reader = MagicMock()
        self.backend = SimpleNamespace(config={"native_engine_reads": True, "hard_wall_time": True},
            backend_id="deployment", implementation="frozen", _connect=MagicMock(), _engine_reader=self.reader,
            journal=SimpleNamespace(read=MagicMock(return_value=self.job)), _name=lambda _: "owned",
            _inspect=MagicMock(return_value=self.native))
        self.armed = MagicMock()

    def test_altered_handoff_is_refused_without_a_connection(self):
        for changes in ({"deadline": 130}, {"request_digest": "changed"}, {"container_id": "b"*64},
                        {"container_id": "owned"}, {"backend_id": "other"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                watch_one(self.backend, {**self.offer, **changes}, armed=self.armed)
        self.job["status"]["uncertainty"] = True
        with self.assertRaises(SubmissionConflict):
            watch_one(self.backend, self.offer, armed=self.armed)
        self.armed.assert_not_called()
        self.backend._connect.assert_not_called()

    def test_mount_order_does_not_change_identity_but_sources_and_duplicates_do(self):
        mounts = [{"Destination": "/a", "Source": "/host/a"}, {"Destination": "/b", "Source": "/host/b"}]
        self.job["native"]["Mounts"] = mounts
        self.assertTrue(_verify_target({**self.native, "Mounts": mounts[::-1]}, self.job))
        for changed in ([*mounts, mounts[0]], [mounts[0], {**mounts[1], "Source": "/changed"}]):
            with self.assertRaises(SubmissionConflict):
                _verify_target({**self.native, "Mounts": changed}, self.job)

    def test_no_release_without_fresh_marker_and_durable_single_use_intent(self):
        self.job["request"]["host_guard"] = "pid1-usr1.v1"
        self.job["cancel_requested"] = False
        self.offer["request_digest"] = request_digest(self.job["request"])
        self.backend.journal.lock = lambda _: nullcontext()
        self.backend.journal.save = MagicMock()
        logs = SimpleNamespace(stdout=b"", stderr=b"unexpected marker", returncode=0)
        self.backend._command = MagicMock(return_value=logs)
        cutoff = 1 << 62
        self.assertFalse(_reserve_release(self.backend, self.offer, self.job, cutoff))
        logs.stderr = b"optpilot.waiting-for-host.v1\n"
        self.job["cancel_requested"] = True
        self.assertFalse(_reserve_release(self.backend, self.offer, self.job, cutoff))
        self.backend.journal.save.assert_not_called()
        self.job["cancel_requested"] = False
        self.assertFalse(_reserve_release(self.backend, self.offer, self.job, 0))
        self.assertTrue(_reserve_release(self.backend, self.offer, self.job, cutoff))
        self.assertFalse(_reserve_release(self.backend, self.offer, self.job, cutoff))
        self.backend.journal.save.assert_called_once()
        with self.assertRaises(SubmissionConflict):
            _reserve_release(self.backend, {**self.offer, "deadline": 200}, self.job, cutoff)

    def test_replacement_restart_new_pid_or_different_mounts_prevent_dispatch(self):
        for changes in ({"Id": "b"*64}, {"Name": "/changed"}, {"RestartCount": 1},
                        {"Config": {"Labels": {}}}, {"Mounts": [{"Source": "different"}]},
                        {"State": {**self.native["State"], "Pid": 35}},
                        {"State": {**self.native["State"], "StartedAt": "1970-01-01T00:01:32Z"}}):
            def stop(identity, *, authorize):
                self.assertEqual(identity, self.container)
                authorize({**self.native, **changes})
                self.fail("A different task was authorized for stopping")

            self.reader._stop_verified.side_effect = stop
            with self.subTest(changes=changes), self.assertRaises(SubmissionConflict):
                watch_one(self.backend, self.offer, armed=self.armed)

    def test_clock_rollback_and_lost_stop_receipt_do_not_claim_completion(self):
        def stop(identity, *, authorize):
            self.assertTrue(authorize(self.native))
            raise DockerEngineStopUnconfirmed("response lost")

        self.reader._stop_verified.side_effect = stop
        with patch("optpilot._docker_execution_host_guard.time.time_ns",
                   side_effect=[117_000_000_000, 118_000_000_000, 117_000_000_000]):
            with self.assertRaisesRegex(SubmissionConflict, "backwards"):
                watch_one(self.backend, self.offer, armed=self.armed)
        self.reader._stop_verified.reset_mock()
        self.reader.inspect_container.return_value = self.native
        pending = watch_one(self.backend, self.offer, armed=self.armed)
        self.assertFalse(pending["terminal"])
        self.assertTrue(pending["response_unconfirmed"])
        self.reader._stop_verified.assert_called_once()

    def test_finish_while_waiting_needs_no_stop_and_preserves_actual_time(self):
        terminal = deepcopy(self.native)
        terminal["State"].update(Status="exited", Running=False, Paused=False, Pid=0,
                                 ExitCode=0, FinishedAt="1970-01-01T00:01:59Z")
        self.reader.inspect_container.return_value = terminal

        def stop(identity, *, authorize):
            self.assertFalse(authorize(terminal))
            return None

        self.reader._stop_verified.side_effect = stop
        receipt = watch_one(self.backend, self.offer, armed=self.armed)
        self.assertTrue(receipt["terminal"])
        self.assertTrue(receipt["stop"]["on_time"])
        self.assertIsNone(receipt["stop_requested_at_ns"])

    def test_transient_engine_auth_failure_allows_only_verified_pre_dispatch_retry(self):
        terminal = deepcopy(self.native)
        terminal["State"].update(Status="exited", Running=False, Paused=False, Pid=0,
                                 ExitCode=137, FinishedAt="1970-01-01T00:01:59Z")
        self.reader.inspect_container.return_value = terminal
        attempts = []

        def stop(identity, *, authorize):
            attempts.append(identity)
            if len(attempts) == 1:
                raise DockerEngineStopNotDispatched("not sent")
            self.assertTrue(authorize(self.native))
            return 204

        self.reader._stop_verified.side_effect = stop
        receipt = watch_one(self.backend, self.offer, armed=self.armed)
        self.assertTrue(receipt["terminal"])
        self.assertEqual(receipt["stop_pre_dispatch_retries"], 1)
        self.assertEqual(attempts, [self.container, self.container])

    def test_unavailable_engine_stays_unconfirmed_after_bounded_attempts(self):
        self.reader._stop_verified.side_effect = DockerEngineStopNotDispatched("unavailable")
        self.reader.inspect_container.side_effect = DockerEngineUnavailable("unavailable")
        receipt = watch_one(self.backend, self.offer, armed=self.armed)
        self.assertFalse(receipt["terminal"])
        self.assertTrue(receipt["stop_not_dispatched"])
        self.assertIsNone(receipt["stop_http_status"])
        self.assertEqual(self.reader._stop_verified.call_count, 3)
