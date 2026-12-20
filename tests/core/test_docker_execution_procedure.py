"""Isolated Procedure clock propagation, stream framing and replay safety."""

from collections import deque
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import test_docker_execution_deadline as deadlines
import test_procedure_runtime as procedure
from optpilot import _docker_execution_procedure as wire
from optpilot._content_identity import request_digest
from optpilot._docker_execution_procedure_host import GuardedProcedureHost
from optpilot._docker_execution_resources import stage, staged_request_bytes
from optpilot._evaluation_budget_reservations import BudgetAdmissionRejected
from optpilot._procedure_store import ProcedureConflict
from optpilot.docker_execution_backend import DockerExecutionBackend


class ChannelTests(unittest.TestCase):
    def setUp(self):
        # Abstract sockets and SO_PEERCRED require Linux. Exercise the actual
        # state machine and both peer checks on non-Linux hosts too.
        with patch.object(wire.socket, "socket", return_value=MagicMock()):
            self.channel = wire.Channel()
        self.addCleanup(self.channel.close)

    def test_cursor_only_advances_on_host_commit(self):
        self.channel.receive_stdout(b'{"request":')
        offer = {"after": 0, "reply": None}
        self.assertIsNone(self.channel._exchange(offer)["frame"])
        self.channel.receive_stdout(b'42}\nsecond\n')
        for _ in range(2):
            self.assertEqual(self.channel._exchange(offer)["frame"], '{"request":42}')
        self.assertEqual(self.channel._exchange({**offer, "after": 1})["frame"], "second")
        for count in (False, -1, 3):
            with self.assertRaises(ValueError):
                self.channel._exchange({**offer, "after": count})

    def test_lost_reply_receipt_never_duplicates_stdin(self):
        def send(number, frame):
            return self.channel._exchange({"after": 0, "reply": {"sequence": number, "frame": frame}})
        self.assertEqual(send(7, "reply")["delivered"], 0)
        self.assertEqual(send(7, "reply")["delivered"], 0)
        self.assertEqual(self.channel.pending, deque([(7, b"reply\n")]))
        for number, frame in [(7, "different"), (8, "too early"), (7, "reply\n")]:
            with self.assertRaises(ValueError):
                send(number, frame)
        self.channel.delivered = self.channel.pending.popleft()[0]
        self.assertEqual(send(7, "reply")["delivered"], 7)
        self.assertFalse(self.channel.pending)
        with self.assertRaises(ValueError):
            send(5, "stale")
        send(9, "next")

    def test_invalid_or_excessive_streams_are_refused(self):
        with patch.object(wire, "MAX_STREAM", 6):
            self.channel.receive_stdout(b"a\nb\n")
            with self.assertRaises(ValueError):
                self.channel.receive_stdout(b"cd\n")
        with patch.object(wire, "MAX_LINE", 4), self.assertRaises(ValueError):
            self.channel.receive_stdout(b"1234")

    def test_peer_ownership_precedes_read_and_write(self):
        self.channel.listener.accept.return_value = (MagicMock(), None)
        with patch.object(wire, "_peer", return_value=(2, 65532, 65532)), patch.object(wire, "_receive") as read:
            self.channel.serve()
            read.assert_not_called()
        with patch.object(wire.socket, "socket"), patch.object(wire, "_send") as send:
            for owner in [(2, 0, 0), (1, 65532, 65532)]:
                with patch.object(wire, "_peer", return_value=owner), self.assertRaises(OSError):
                    wire._client()
            send.assert_not_called()


@unittest.skipUnless(os.name == "posix", "POSIX backend authority required")
class GuardedProcedureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.count = 0
        self.backend = DockerExecutionBackend(self.root / "backend", resource_store=self.store,
            image_id=deadlines.IMAGE, hard_wall_time=True, native_engine_reads=True)
        self.host = GuardedProcedureHost(self.backend)
        self.value = procedure.ProcedureRuntimeTest.input(self, "print('ok')")
        self.value["program"]["command"][0] = "python3"
        self.global_limit = {"meter": "wall_time_seconds", "enforcement": "hard", "limit": 60}
        self.value["start"]["evaluation"]["budget"]["limits"] = [self.global_limit]
        self.limits = [{"meter": "wall_time_seconds", "enforcement": "hard", "deadline": time.time() + 55}]
        self.native = self.host.native_input(self.value)
        self.addCleanup(deadlines.HardDeadlineTests.writable, self)

    def prepared(self):
        with patch.object(self.backend, "_connect"), patch.object(
                self.backend, "_qualified_hard_clock_basis", return_value=deadlines.CLOCK):
            result = self.host.prepare(self.native, self.limits)
        self.assertTrue(result["ready"], result)
        return result["request"]

    def test_request_and_source_are_pinned_and_only_startup_goes_to_child(self):
        request = self.prepared()
        self.host.verify(request, self.native, self.limits)
        for change in [{"hard_deadline": time.time() + 65}, {"backend_id": "different"},
                       {"host_guard": None}, {"procedure_channel": None}]:
            with self.assertRaises(ProcedureConflict):
                self.host.verify({**request, **change}, self.native, self.limits)
        directory = self.root / "stage"
        stage(directory, request, self.store, self.backend.worker, procedure_worker=self.backend.procedure_worker)
        runtime = directory / "runtime"
        self.assertEqual((runtime / "_docker_execution_procedure.py").read_bytes(), self.backend.procedure_worker)
        data = json.loads((runtime / "request.json").read_text())
        self.assertEqual(data["hard_deadline"], self.limits[0]["deadline"])
        self.assertEqual(json.loads(data["stdin"]), self.value["start"])
        self.assertNotIn("services", data)
        with self.assertRaises(ValueError):
            staged_request_bytes({k: v for k, v in request.items() if k != "host_guard"})

    def test_unqualified_clock_missing_budget_or_expired_window_prevents_execution(self):
        with patch.object(self.backend, "_connect"):
            self.assertFalse(self.host.prepare(self.native, self.limits)["ready"])
        with self.assertRaises(ValueError):
            self.host.prepare(self.native, [])
        with patch.object(self.backend, "prepare") as prepare, self.assertRaises(BudgetAdmissionRejected):
            self.host.prepare(self.native, [{**self.limits[0], "deadline": time.time() - 1}])
        prepare.assert_not_called()
        for limits in ([], [{**self.global_limit, "enforcement": "admission"}]):
            self.value["start"]["evaluation"]["budget"]["limits"] = limits
            with self.assertRaises(ValueError):
                self.host.native_input(self.value)

    def test_mismatched_identity_or_profile_cannot_reserve_original(self):
        request = self.prepared()
        with patch.object(self.host.store, "admit") as admit, patch.object(self.backend, "submit") as submit:
            with self.assertRaises(ProcedureConflict):
                self.host.submit("procedure:another", request)
            with self.assertRaises(ProcedureConflict):
                self.host.submit("procedure:procedure-1", {**request, "procedure_channel": None})
            admit.assert_not_called()
            submit.assert_not_called()

    def test_lost_transport_does_not_acknowledge_or_duplicate_the_original_service(self):
        request = self.prepared()
        submission = "procedure:procedure-1"
        self.host.store.admit(submission, {"input": self.value, "native_digest": request_digest(request)})
        job = {"request": request, "status": {"status": "running", "uncertainty": False},
               "container_id": "c" * 64}
        frame = {"method": "read_definition", "params": {"ref": "demo"}, "id": "same-id"}
        def response(after, value, delivered=0):
            return MagicMock(returncode=0, stdout=json.dumps({"after": after, "delivered": delivered,
                "frame": json.dumps(value) if value else None}).encode())
        with patch.object(self.backend.journal, "read", return_value=job), patch.object(
                self.backend, "_inspect", return_value={"State": {"Paused": False}}), patch(
                "optpilot._docker_execution_procedure_host._verify_target", return_value=True), patch.object(
                self.backend, "_command") as send:
            self.assertEqual(self.host.poll_requests(submission), [])
            send.assert_not_called()
            job["host_release_intent"] = {}
            send.side_effect = [response(0, frame), response(1, frame), TimeoutError(), response(2, None, 1)]
            first = self.host.poll_requests(submission)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["request"], frame)
            self.assertEqual(self.host.poll_requests(submission), first)
            self.host.reply(submission, {"id": frame["id"], "outcome": "ok", "value": 3})
            self.assertEqual(self.host.request_state(submission, frame["id"])["delivery_counts"], {"pending": 1})
            reopened = GuardedProcedureHost(self.backend)
            self.assertFalse(reopened.poll_requests(submission))
            self.assertEqual(reopened.request_state(submission, frame["id"])["delivery_counts"], {"sent": 1})
            offers = [json.loads(item.kwargs["input"]) for item in send.call_args_list]
            self.assertEqual(offers[-2], offers[-1])
            self.assertEqual(offers[-1]["after"], 2)
