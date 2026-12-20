"""Closed procedure wire formats; service authorization remains with Core."""

from __future__ import annotations

from .definition_validation import DEFINITION_SCHEMA, validate_definition_document
from .sdk.protocol import _validator, decode_json, encode_json, validate_request, validate_result, error_result


MAX_JSON = 8 * 1024 * 1024
FORMAT = "optpilot.local-procedure.v1"
MEASUREMENT_SUMMARY_VIEW = "summary"
SERVICE_FIELDS = {
    "read_definition": ("ref",), "read_artifact": ("ref",), "save_artifact": ("path",),
    "read_record": ("record_ids",), "use_tool": ("backend", "tool", "arguments"),
    "open_system": ("environment", "initial", "events"), "list_requests": ("connection_id",),
    "assign_request": ("connection_id", "request_id", "expected_revision", "target"),
    "system_extension": ("connection_id", "name", "arguments"),
    "advance_system": ("connection_id", "until"), "close_system": ("connection_id", "action"),
    "start_candidate": ("participant", "candidate", "task"), "start_generator": ("participant",),
    "poll_trial_requests": (), "complete_trial": ("submission_id", "completion"),
    "measure": ("request",), "get_measurement": ("measurement_id",),
    "end_measurement": ("measurement_id", "reason"), "get_program": ("run_id",),
    "close_candidate": ("candidate_run_id",), "select_candidate": ("participant", "candidate", "evidence"),
    "score": ("measurement_ids",),
}


def copy(value, maximum=MAX_JSON):
    return decode_json(encode_json(value, max_bytes=maximum), max_bytes=maximum)


def shape(value, fields, label):
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError(label + " contains incorrect fields.")


def text(value, label):
    if type(value) is not str or not value or "\0" in value or len(value.encode()) > 512:
        raise ValueError(label + " must contain 1..512 UTF-8 bytes without NUL.")
    return value


def bounded(value, label, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(label + " is outside its integer bounds.")
    return value


def input_value(value, *, max_line_bytes):
    value = copy(value)
    shape(value, ("program", "start", "services"), "Procedure input")
    program, start, services = value["program"], value["start"], value["services"]
    shape(program, ("source", "command", "options_schema"), "ProgramRef")
    shape(program["source"], ("class", "ref"), "ProgramRef.source")
    from .definition_resources import _resource_ref
    _resource_ref(program["source"], expected="Directory")
    if (type(program["command"]) is not list or not 1 <= len(program["command"]) <= 256
            or any(type(argument) is not str or "\0" in argument or len(argument.encode()) > 16384
                   for argument in program["command"]) or not program["command"][0]):
        raise ValueError("ProgramRef.command is not a bounded command vector.")
    options = _validator(program["options_schema"])
    shape(start, ("type", "program_run_id", "role", "options", "evaluation"), "Procedure ProgramStart")
    if start["type"] != "program_started" or start["role"] != "procedure":
        raise ValueError("This trusted local host accepts only procedure ProgramStart.")
    text(start["program_run_id"], "program_run_id")
    options.validate(start["options"])
    # ProgramStart carries the article's Evaluation value, i.e. the definition
    # spec. Definition envelopes are an author/storage format, not this wire.
    document = {"$schema": DEFINITION_SCHEMA, "kind": "Evaluation", "spec": start["evaluation"]}
    if not validate_definition_document(document).valid:
        raise ValueError("ProgramStart.evaluation must be a complete valid Evaluation.")
    if (start["evaluation"]["procedure"] != program
            or start["evaluation"]["procedure_options"] != start["options"]):
        raise ValueError("ProgramStart differs from the Evaluation's fixed procedure or options.")
    if type(services) is not dict or set(services) - set(SERVICE_FIELDS):
        raise ValueError("Only article procedure/shared services can be offered.")
    for contract in services.values():
        shape(contract, ("params_schema", "result_schema"), "Procedure service contract")
        _validator(contract["params_schema"])
        _validator(contract["result_schema"])
    encode_json(start, max_bytes=max_line_bytes - 1)
    return value


def request_value(value, *, maximum):
    value = copy(validate_request(value), maximum - 1)
    text(value["id"], "ServiceRequest.id")
    if type(value["params"]) is not dict:
        raise ValueError("ServiceRequest.params must be an object.")
    encode_json({"id": value["id"], **error_result("rejected", "identity_conflict", "Request identity differs.")},
                max_bytes=maximum - 1)
    return value


def reply_value(value, request, services, *, maximum):
    value = copy(value, maximum - 1)
    if type(value) is not dict or value.get("id") != request["id"]:
        raise ValueError("ServiceReply identity differs from its original request.")
    result = {key: item for key, item in value.items() if key != "id"}
    validate_result(result)
    if result["outcome"] == "ok":
        _validator(services[request["method"]]["result_schema"]).validate(result["value"])
    return value


def service_error(request, services):
    method = request["method"]
    if method not in services:
        return error_result("unsupported", "service_unsupported", "Service is not offered by this procedure host.")
    try:
        params = request["params"]
        fields = SERVICE_FIELDS[method]
        if method == "get_measurement" and type(params) is dict and params.get("view") == MEASUREMENT_SUMMARY_VIEW:
            fields += ("view",)
        shape(params, fields, "Service parameters")
        _validator(services[method]["params_schema"]).validate(params)
    except Exception:
        return error_result("rejected", "invalid_params", "Parameters do not satisfy the fixed service contract.")
    return None


def closed(properties):
    return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


PROGRAM_SCHEMA = closed({
    "source": closed({"class": {"const": "Directory"},
                       "ref": {"type": "string", "pattern": r"^directory:sha256:[0-9a-f]{64}$"}}),
    "command": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string"}},
    "options_schema": {"type": ["object", "boolean"]},
})
START_SCHEMA = closed({"type": {"const": "program_started"}, "program_run_id": {"type": "string", "minLength": 1},
                       "role": {"const": "procedure"}, "options": {}, "evaluation": {"type": "object"}})
SERVICES_SCHEMA = {"type": "object", "propertyNames": {"enum": sorted(SERVICE_FIELDS)},
                   "additionalProperties": closed({"params_schema": {"type": ["object", "boolean"]},
                                                    "result_schema": {"type": ["object", "boolean"]}})}
INPUT_SCHEMA = closed({"program": PROGRAM_SCHEMA, "start": START_SCHEMA, "services": SERVICES_SCHEMA})
RESULT_SCHEMA = closed({"exit_code": {"type": ["integer", "null"]}, "stderr": {"type": "string"},
                        "stderr_bytes": {"type": "integer", "minimum": 0}, "stderr_truncated": {"type": "boolean"},
                        "protocol_error": {"type": ["string", "null"]}, "cancelled": {"type": "boolean"}})
REQUEST_SCHEMA = closed({"format": {"const": FORMAT}, "backend_id": {"type": "string"},
                         "implementation": {"type": "string"}, "python": {"type": "object"},
                         "input": INPUT_SCHEMA})
