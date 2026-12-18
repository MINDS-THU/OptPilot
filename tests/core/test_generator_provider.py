"""The isolated provider adapts the Generator wire to its private spool."""

from copy import deepcopy
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from optpilot.candidate_runtime import CandidateDockerBackend, freeze_generator_sdk
from optpilot.definition_resources import freeze_directory
from optpilot.sdk import candidate_protocol
from optpilot.sdk.candidate_protocol import CandidateProtocolError, encode_json, validate_generator_service_params


@unittest.skipUnless(os.name == "posix", "Isolated provider requires POSIX")
class GeneratorProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = self.directory / "store"
        source = self.directory / "source"
        source.mkdir()
        (source / "main.py").write_text("raise AssertionError('unit tests never launch this program')\n")
        program = {"source": freeze_directory(self.store, source), "command": ["python", "main.py"],
                   "options_schema": {"type": "null"}}
        self.start = {"type": "program_started", "role": "generator", "program_run_id": "g1", "options": None,
                      "instances": ["instance-1"]}
        self.value = {"program": program, "sdk": freeze_generator_sdk(self.store), "resources": [],
                      "start": {"message_id": "start-g1", "sequence": 1, "payload": self.start}}
        self.backend = CandidateDockerBackend(self.directory / "provider", resource_store=self.store, image_id="sha256:" + "1" * 64)
        self.request = {"id": "q1", "method": "get_trial", "params": {"submission_id": "trial-1"}}

    def prepare(self):
        with patch.object(self.backend, "_connect"):
            result = self.backend.prepare(self.value, [])
        self.assertTrue(result["ready"], result["issues"])
        return result["request"]

    def make_test_guardian(self, request):
        path = Path(sys.modules[CandidateDockerBackend.__module__].__file__).with_name("_candidate_guardian.py")
        spec = importlib.util.spec_from_file_location("generator_guardian_test", path)
        guardian = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"candidate_protocol": candidate_protocol}), patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(guardian)
        guardian.CONTROL = self.directory / "guardian"
        guardian.CONTROL.mkdir()
        return guardian.Spool({"start": request["input"]["start"], **request["caps"]})

    def test_raw_stdio_spool_keeps_each_attempt_and_prevents_unassociated_replies(self):
        request = self.prepare()
        spool = self.make_test_guardian(request)
        self.assertEqual(spool.stdin_line(encode_json(self.value["start"])), encode_json(self.start) + b"\n")
        spool.receive_stdout(encode_json(self.request))
        spool.receive_stdout(encode_json(self.request))
        other = {**self.request, "params": {"submission_id": "trial-2"}}
        spool.receive_stdout(encode_json(other))
        self.assertEqual([item["payload"] for item in spool.poll(0, 10)], [self.request, self.request, other])
        self.assertEqual([item["sequence"] for item in spool.poll(0, 10)], [1, 2, 3])
        self.assertEqual([item["payload"] for item in spool.poll(2, 10)], [other])
        reply = {"id": "q2", "outcome": "ok", "value": None}
        envelope = {"message_id": "reply-g1-q2", "sequence": 2, "payload": reply}
        with self.assertRaisesRegex(ValueError, "no request"):
            spool.put("outbound", envelope)
        reply["id"] = "q1"
        self.assertEqual(spool.put("outbound", envelope)["phase"], "queued")
        self.assertEqual(spool.stdin_line(encode_json(envelope)), encode_json(reply) + b"\n")

    def test_frozen_role_and_instance_grants_are_checked_before_provider_io(self):
        self.assertEqual(self.backend._request(self.prepare())["input"], self.value)
        for changed in ({"evaluation": {}}, {"instances": ["duplicate", "duplicate"]}, {"role": "procedure"}, {"options": 0}):
            with self.subTest(start=changed), patch.object(self.backend, "_connect") as connect:
                value = deepcopy(self.value)
                value["start"]["payload"].update(changed)
                self.assertFalse(self.backend.prepare(value, [])["ready"])
                connect.assert_not_called()
        with patch.object(self.backend, "_connect") as connect:
            self.assertFalse(self.backend.prepare({**self.value, "resources": [self.value["program"]["source"]]}, [])["ready"])
            connect.assert_not_called()
        validate_generator_service_params(self.request)
        with self.assertRaisesRegex(CandidateProtocolError, "outside the Generator role"):
            validate_generator_service_params({"id": "q", "method": "read_record", "params": {"record_ids": []}})

    def test_provider_poll_and_reply_only_use_original_generator_execution(self):
        request = self.prepare()
        for identity in ("original", "other"):
            self.backend.journal.admit(identity, request, {"container_id": identity, "phase": "start_intent"})
        output = {"message_id": "generator-request:1", "sequence": 1, "payload": self.request}
        reply = {"message_id": "reply-q1", "sequence": 2, "payload": {"id": "q1", "outcome": "ok", "value": None}}
        receipt = {"message_id": "reply-q1", "sequence": 2, "phase": "sent"}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect_container"), \
                patch.object(self.backend, "_rpc", side_effect=[[output], receipt]) as rpc:
            self.assertEqual(self.backend.poll_output("original"), [output])
            with self.assertRaisesRegex(ValueError, "no request"):
                self.backend.deliver_input("other", reply)
            self.assertEqual(self.backend.deliver_input("original", reply), receipt)
            self.assertEqual(self.backend.deliver_input("original", reply), receipt)
            self.assertEqual(rpc.call_count, 2)
