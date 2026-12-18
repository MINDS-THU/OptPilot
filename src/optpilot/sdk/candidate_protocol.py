"""Bounded, stdlib-only Candidate envelopes from the article's program channel.

Directions are relative to Core: inbound is CandidateOutput, outbound is
CandidateInput. This module validates wire shape only; the trusted coordinator
still checks actor ownership, current permissions, lifecycle and business
schemas. Ordinary JSON data is never interpreted as a resource or raw record.
"""

from __future__ import annotations

import json
import math


DEFAULT_MAX_LINE_BYTES = 1024 * 1024
_CALL_STATUSES = {"submitted", "accepted", "running", "succeeded", "rejected", "failed", "cancelled"}
_RESULT_STATUSES = {"pending", "available", "incomplete", "unavailable"}
_INPUTS = {
    "program_started": (("program_run_id", "role", "options"), ()),
    "background_started": (("measurement_id", "context"), ()),
    "measurement_started": (("measurement_id", "decisions", "context"), ()),
    "observation": (("measurement_id", "decision", "observation_id", "phase", "available"), ("data", "reply_handle", "operation")),
    "submission_received": (("measurement_id", "submission_id", "call_id"), ()),
    "call_feedback": (("measurement_id", "call_id", "category", "status", "uncertainty", "result_status"), ("data",)),
    "reply_revoked": (("measurement_id", "reply_handle"), ()),
    "reward": (("measurement_id", "decision", "reward_id", "data", "final"), ()),
    "measurement_ended": (("measurement_id", "reason"), ()),
    "background_ended": (("measurement_id",), ()),
    "call_query": (("query_id", "call_id", "status", "uncertainty", "result_status"), ()),
    "cancel_received": (("cancel_id", "call_id", "accepted"), ()),
    "service_result": (("service_id", "outcome"), ("value",)),
    "interface_error": (("related_message_id", "code"), ()),
}
_OUTPUTS = {
    "submit_value": (("submission_id", "measurement_id", "decision", "operation", "value"), ("reply_handle",)),
    "query_call": (("query_id", "call_id"), ()),
    "cancel_call": (("cancel_id", "call_id"), ()),
    "service_call": (("service_id", "service", "arguments"), ()),
    "resume": (("after_sequence",), ()),
}
_IDENTITIES = {"program_run_id", "measurement_id", "observation_id", "submission_id", "call_id", "reply_handle",
               "reward_id", "query_id", "cancel_id", "service_id", "related_message_id"}


class CandidateProtocolError(ValueError):
    """Invalid, conflicting or oversized Candidate channel data."""


def _bound(value, name, minimum=1):
    if type(value) is not int or value < minimum:
        raise CandidateProtocolError(name + " must be an integer >= " + str(minimum) + ".")


def _json_value(value):
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 64:
            raise CandidateProtocolError("JSON nesting exceeds 64 levels.")
        if item is None or type(item) in (str, bool, int):
            continue
        if type(item) is float and math.isfinite(item):
            continue
        if type(item) is list:
            pending.extend((child, depth + 1) for child in item)
        elif type(item) is dict and all(type(key) is str for key in item):
            pending.extend((child, depth + 1) for child in item.values())
        else:
            raise CandidateProtocolError("Only finite JSON values with string object keys are allowed.")


def encode_json(value, *, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Strict canonical JSON used by the independently frozen minimal SDK."""
    _bound(max_bytes, "max_bytes")
    _json_value(value)
    result = bytearray()
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).iterencode(value):
            result.extend(chunk.encode("utf-8"))
            if len(result) > max_bytes:
                raise CandidateProtocolError("JSON exceeds the configured byte limit.")
    except (ValueError, UnicodeError, RecursionError) as error:
        raise CandidateProtocolError("Invalid or oversized JSON encoding.") from error
    return bytes(result)


def decode_json(data, *, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Decode bounded UTF-8 without duplicate keys, nonfinite numbers or coercion."""
    _bound(max_bytes, "max_bytes")
    if type(data) is not bytes or len(data) > max_bytes:
        raise CandidateProtocolError("JSON input must be bounded bytes.")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise CandidateProtocolError("Duplicate JSON object key.")
            result[key] = value
        return result

    def constant(_):
        raise CandidateProtocolError("Nonfinite JSON number.")

    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        _json_value(result)
        return result
    except (ValueError, UnicodeError, RecursionError) as error:
        raise CandidateProtocolError("Invalid JSON input.") from error


def _shape(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise CandidateProtocolError("Candidate message fields do not match its declared type.")


def _text(value, name, *, empty=False):
    if type(value) is not str or (not empty and not value):
        raise CandidateProtocolError(name + " must be " + ("a string." if empty else "a nonempty string."))


def _choice(value, choices, name):
    if type(value) is not str or value not in choices:
        raise CandidateProtocolError("Invalid " + name + ".")


def _boolean(value, name):
    if type(value) is not bool:
        raise CandidateProtocolError(name + " must be a boolean.")


GENERATOR_SERVICE_FIELDS = {
    "publish_candidate": ("candidate",), "submit_trial": ("request",),
    "get_trial": ("submission_id",), "poll_trials": ("submission_ids",),
    "cancel_trial": ("submission_id",), "finish": ("candidates",),
    "read_artifact": ("ref",), "save_artifact": ("path",), "use_tool": ("backend", "tool", "arguments"),
}


def validate_generator_wire(value, *, kind, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Validate the Generator's raw stdio protocol before handing it to Core."""
    value = decode_json(encode_json(value, max_bytes=max_bytes), max_bytes=max_bytes)
    if kind == "start":
        _shape(value, ("type", "program_run_id", "role", "options", "instances"))
        _choice(value["type"], {"program_started"}, "Generator startup type")
        _choice(value["role"], {"generator"}, "Generator startup role")
        _text(value["program_run_id"], "program_run_id")
        instances = value["instances"]
        if type(instances) is not list or any(type(item) is not str or not item for item in instances):
            raise CandidateProtocolError("Generator instances must contain nonempty version references.")
        if len(instances) != len(set(instances)):
            raise CandidateProtocolError("Generator instances must be distinct.")
    elif kind == "request":
        _shape(value, ("id", "method", "params"))
        _text(value["method"], "ServiceRequest.method")
        if type(value["params"]) is not dict:
            raise CandidateProtocolError("ServiceRequest.params must be an object.")
    elif kind == "reply":
        _shape(value, ("id", "outcome"), ("value", "error"))
        _choice(value["outcome"], {"ok", "rejected", "unsupported", "failed", "unconfirmed"}, "ServiceReply outcome")
        if value["outcome"] == "ok":
            _shape(value, ("id", "outcome", "value"))
        else:
            _shape(value, ("id", "outcome", "error"))
            _shape(value["error"], ("code", "message", "details"))
            _text(value["error"]["code"], "MethodError.code")
            _text(value["error"]["message"], "MethodError.message", empty=True)
    else:
        raise CandidateProtocolError("Unknown Generator wire message kind.")
    if kind != "start":
        _text(value["id"], "Service identity")
        if len(value["id"].encode("utf-8")) > 512 or "\0" in value["id"]:
            raise CandidateProtocolError("Service identity must contain at most 512 UTF-8 bytes without NUL.")
    return value


def validate_generator_service_params(request):
    """Check the Generator's method and exact named parameters for service dispatch."""
    fields = GENERATOR_SERVICE_FIELDS.get(request["method"])
    if fields is None:
        raise CandidateProtocolError("Service is outside the Generator role.")
    _shape(request["params"], fields)


def program_wire(start):
    """Derive the transport protocol from the immutable provider startup frame."""
    payload = start.get("payload") if type(start) is dict else None
    return "generator" if type(payload) is dict and payload.get("role") == "generator" else "candidate"


def validate_program_transport(value, *, direction, wire, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Validate the bounded private frame sent between the host and guardian."""
    if wire == "candidate":
        return validate_candidate_envelope(value, direction=direction, max_bytes=max_bytes)
    if wire != "generator" or direction not in ("inbound", "outbound"):
        raise CandidateProtocolError("Unknown program transport wire or direction.")
    value = decode_json(encode_json(value, max_bytes=max_bytes), max_bytes=max_bytes)
    _shape(value, ("message_id", "sequence", "payload"))
    _text(value["message_id"], "message_id")
    _bound(value["sequence"], "sequence")
    kind = "request" if direction == "inbound" else "start" if value["sequence"] == 1 else "reply"
    validate_generator_wire(value["payload"], kind=kind, max_bytes=max_bytes)
    return value


def validate_candidate_envelope(value, *, direction, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Return an independent canonical JSON copy of one exact wire envelope.

    Bounded serialization happens before validation. Sequence monotonicity,
    duplicate identity and delivery authority belong to the session journals,
    not this stateless validator. Unknown directions fail closed.
    """
    if direction not in ("inbound", "outbound"):
        raise CandidateProtocolError("direction must be inbound or outbound relative to Core.")
    value = decode_json(encode_json(value, max_bytes=max_bytes), max_bytes=max_bytes)
    _shape(value, ("message_id", "sequence", "payload"))
    _text(value["message_id"], "message_id")
    _bound(value["sequence"], "sequence")
    payload = value["payload"]
    if type(payload) is not dict:
        raise CandidateProtocolError("Candidate payload must be an object.")
    kind = payload.get("type")
    _text(kind, "payload.type")
    declarations = _OUTPUTS if direction == "inbound" else _INPUTS
    if kind not in declarations:
        raise CandidateProtocolError("Message type is not valid in this direction.")
    required, optional = declarations[kind]
    _shape(payload, ("type", *required), optional)
    for field in _IDENTITIES & payload.keys():
        _text(payload[field], field)
    for field in ("decision", "operation"):
        if field in payload:
            _text(payload[field], field, empty=True)
    if kind == "program_started":
        _choice(payload["role"], {"candidate", "background"}, "program role")
    elif kind == "measurement_started":
        if type(payload["decisions"]) is not list or any(type(item) is not str for item in payload["decisions"]):
            raise CandidateProtocolError("decisions must be a string array.")
    elif kind == "observation":
        _choice(payload["phase"], {"initial", "update"}, "observation phase")
        _boolean(payload["available"], "available")
        if ("data" in payload) != payload["available"]:
            raise CandidateProtocolError("Observation data is present exactly when available is true.")
        if ("reply_handle" in payload) != ("operation" in payload):
            raise CandidateProtocolError("Observation reply_handle and operation must appear together.")
    elif kind in ("call_feedback", "call_query"):
        _choice(payload["status"], _CALL_STATUSES, "call status")
        _boolean(payload["uncertainty"], "uncertainty")
        _choice(payload["result_status"], _RESULT_STATUSES, "result_status")
        if payload["status"] in ("failed", "rejected", "cancelled") and payload["result_status"] != "unavailable":
            raise CandidateProtocolError("Non-success terminal calls require unavailable result_status.")
        if kind == "call_feedback":
            _choice(payload["category"], {"status", "progress", "terminal"}, "feedback category")
            if payload["category"] == "status" and "data" in payload:
                raise CandidateProtocolError("Status feedback cannot contain business data.")
            if payload["category"] == "terminal" and payload["result_status"] == "pending":
                raise CandidateProtocolError("Pending result acquisition requires status feedback.")
    elif kind == "reward":
        _boolean(payload["final"], "final")
    elif kind == "measurement_ended":
        _choice(payload["reason"], {"task_stop", "procedure", "system_end", "safety", "budget", "cancelled", "failed"}, "measurement end reason")
    elif kind == "cancel_received":
        _boolean(payload["accepted"], "accepted")
    elif kind == "service_result":
        _choice(payload["outcome"], {"ok", "rejected", "failed", "unconfirmed"}, "service outcome")
        if ("value" in payload) != (payload["outcome"] == "ok"):
            raise CandidateProtocolError("Service result value is present exactly for outcome ok.")
    elif kind == "interface_error":
        _choice(payload["code"], {"invalid_message", "identity_conflict", "forbidden", "not_found", "unsupported"}, "interface error code")
    elif kind == "service_call":
        _choice(payload["service"], {"read_artifact", "save_artifact", "use_tool"}, "Candidate shared service")
    elif kind == "resume":
        _bound(payload["after_sequence"], "after_sequence", 0)
    return value


def decode_candidate_envelope(data, *, direction, max_bytes=DEFAULT_MAX_LINE_BYTES):
    return validate_candidate_envelope(decode_json(data, max_bytes=max_bytes), direction=direction, max_bytes=max_bytes)


def encode_candidate_envelope(value, *, direction, max_bytes=DEFAULT_MAX_LINE_BYTES):
    return encode_json(validate_candidate_envelope(value, direction=direction, max_bytes=max_bytes), max_bytes=max_bytes)


__all__ = ["CandidateProtocolError", "DEFAULT_MAX_LINE_BYTES", "decode_candidate_envelope",
           "encode_candidate_envelope", "validate_candidate_envelope"]
