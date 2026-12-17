"""The complete Candidate wire vocabulary, independently of actor authority."""

from copy import deepcopy
import importlib.util
from pathlib import Path
import unittest

from optpilot.sdk.candidate_protocol import (
    CandidateProtocolError, decode_candidate_envelope, encode_candidate_envelope, validate_candidate_envelope,
)


INPUTS = [
    {"type": "program_started", "program_run_id": "p", "role": "candidate", "options": None},
    {"type": "background_started", "measurement_id": "m", "context": None},
    {"type": "measurement_started", "measurement_id": "m", "decisions": [""], "context": 0},
    {"type": "observation", "measurement_id": "m", "decision": "", "observation_id": "o", "phase": "initial", "available": True, "data": None},
    {"type": "submission_received", "measurement_id": "m", "submission_id": "s", "call_id": "c"},
    {"type": "call_feedback", "measurement_id": "m", "call_id": "c", "category": "terminal", "status": "succeeded",
     "uncertainty": False, "result_status": "available", "data": 0},
    {"type": "reply_revoked", "measurement_id": "m", "reply_handle": "h"},
    {"type": "reward", "measurement_id": "m", "decision": "d", "reward_id": "r", "data": None, "final": True},
    {"type": "measurement_ended", "measurement_id": "m", "reason": "procedure"},
    {"type": "background_ended", "measurement_id": "m"},
    {"type": "call_query", "query_id": "q", "call_id": "c", "status": "running", "uncertainty": True, "result_status": "pending"},
    {"type": "cancel_received", "cancel_id": "x", "call_id": "c", "accepted": False},
    {"type": "service_result", "service_id": "v", "outcome": "ok", "value": None},
    {"type": "interface_error", "related_message_id": "bad", "code": "forbidden"},
]
OUTPUTS = [
    {"type": "submit_value", "submission_id": "s", "measurement_id": "m", "decision": "", "operation": "", "value": None},
    {"type": "query_call", "query_id": "q", "call_id": "c"},
    {"type": "cancel_call", "cancel_id": "x", "call_id": "c"},
    {"type": "service_call", "service_id": "v", "service": "read_artifact", "arguments": {"ref": "business-data"}},
    {"type": "resume", "after_sequence": 0},
]


def envelope(payload):
    return {"message_id": "message", "sequence": 1, "payload": deepcopy(payload)}


class CandidateProtocolTests(unittest.TestCase):
    def test_all_article_variants_round_trip_with_core_relative_directions(self):
        for direction, payloads in (("outbound", INPUTS), ("inbound", OUTPUTS)):
            for payload in payloads:
                with self.subTest(direction=direction, kind=payload["type"]):
                    original = envelope(payload)
                    saved = validate_candidate_envelope(original, direction=direction)
                    self.assertEqual(saved, original)
                    self.assertIsNot(saved, original)
                    self.assertIsNot(saved["payload"], original["payload"])
                    self.assertEqual(decode_candidate_envelope(encode_candidate_envelope(original, direction=direction), direction=direction), original)
                    with self.assertRaises(CandidateProtocolError):
                        validate_candidate_envelope(original, direction="inbound" if direction == "outbound" else "outbound")

    def test_unknown_fields_and_procedure_or_raw_system_envelopes_are_rejected(self):
        for value in ({"id": "request", "method": "read_definition", "params": {}},
                      {**envelope(OUTPUTS[0]), "system_id": "system"},
                      envelope({**OUTPUTS[0], "principal": {"role": "procedure"}}),
                      envelope({"type": "call", "call_id": "c", "operation": "op", "arguments": None})):
            with self.subTest(value=value), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(value, direction="inbound")

    def test_observation_availability_and_opaque_reply_pairing(self):
        original = deepcopy(INPUTS[3])
        for changes in ({"available": False}, {"reply_handle": "h"}, {"operation": "op"}, {"available": 1}):
            with self.subTest(changes=changes), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(envelope({**original, **changes}), direction="outbound")
        missing = {key: value for key, value in original.items() if key != "data"}
        with self.assertRaises(CandidateProtocolError):
            validate_candidate_envelope(envelope(missing), direction="outbound")
        self.assertEqual(validate_candidate_envelope(envelope({**missing, "available": False}), direction="outbound")["payload"]["available"], False)
        self.assertEqual(validate_candidate_envelope(envelope({**original, "reply_handle": "opaque", "operation": ""}), direction="outbound")["payload"]["reply_handle"], "opaque")

    def test_call_feedback_and_service_result_do_not_invent_missing_values(self):
        for payload in ({**INPUTS[5], "status": "failed"}, {**INPUTS[5], "category": "status"},
                        {**INPUTS[5], "result_status": "pending"},
                        {"type": "service_result", "service_id": "v", "outcome": "ok"},
                        {"type": "service_result", "service_id": "v", "outcome": "failed", "value": None}):
            with self.subTest(payload=payload), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(envelope(payload), direction="outbound")
        for outcome in ("rejected", "failed", "unconfirmed"):
            self.assertEqual(validate_candidate_envelope(envelope({"type": "service_result", "service_id": "v", "outcome": outcome}),
                                                        direction="outbound")["payload"]["outcome"], outcome)

    def test_strict_json_nonfinite_duplicate_depth_and_byte_limits(self):
        for data in (b'{"message_id":"a","message_id":"b","sequence":1,"payload":{"type":"resume","after_sequence":0}}',
                     b'{"message_id":"a","sequence":1,"payload":{"type":"submit_value","value":NaN}}', b'\xff'):
            with self.subTest(data=data), self.assertRaises(CandidateProtocolError):
                decode_candidate_envelope(data, direction="inbound")
        for data in (float("nan"), float("inf"), {1: "not-json"}, (1, 2)):
            with self.subTest(data=data), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(envelope({**OUTPUTS[0], "value": data}), direction="inbound")
        value = None
        for _ in range(70):
            value = [value]
        with self.assertRaises(CandidateProtocolError):
            validate_candidate_envelope(envelope({**OUTPUTS[0], "value": value}), direction="inbound")
        for maximum in (True, 0, -1, 10):
            with self.subTest(maximum=maximum), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(envelope(OUTPUTS[0]), direction="inbound", max_bytes=maximum)

    def test_integer_and_enum_fields_do_not_coerce_bool_float_or_unknown_values(self):
        for sequence in (True, 0, -1, 1.0, "1"):
            with self.subTest(sequence=sequence), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope({**envelope(OUTPUTS[0]), "sequence": sequence}, direction="inbound")
        for after in (True, -1, 0.0):
            with self.subTest(after=after), self.assertRaises(CandidateProtocolError):
                validate_candidate_envelope(envelope({"type": "resume", "after_sequence": after}), direction="inbound")
        with self.assertRaises(CandidateProtocolError):
            validate_candidate_envelope(envelope({**INPUTS[0], "role": "procedure"}), direction="outbound")
        with self.assertRaises(CandidateProtocolError):
            validate_candidate_envelope(envelope(OUTPUTS[0]), direction="program")

    def test_business_data_is_not_interpreted_as_protocol_or_resource_fields(self):
        data = {"type": "raw-record-lookalike", "system_id": "private business value", "class": "File", "ref": "not-a-resource"}
        saved = validate_candidate_envelope(envelope({**OUTPUTS[0], "value": data}), direction="inbound")
        self.assertEqual(saved["payload"]["value"], data)

    def test_protocol_module_loads_without_core_or_third_party_dependencies(self):
        path = Path(__file__).resolve().parents[2] / "src/optpilot/sdk/candidate_protocol.py"
        spec = importlib.util.spec_from_file_location("standalone_candidate_protocol", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.validate_candidate_envelope(envelope(OUTPUTS[-1]), direction="inbound"), envelope(OUTPUTS[-1]))


if __name__ == "__main__":
    unittest.main()
