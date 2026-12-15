"""Fixed native formats for the local Docker execution provider."""

from __future__ import annotations

import math

from jsonschema import Draft202012Validator

from .sdk.protocol import decode_json, encode_json


# Two 256 KiB channels, worst-case JSON escaping plus raw base64 and evidence
# re-encoding remain bounded below this cap; no suffix parsing is permitted.
MAX_JSON = 8 * 1024 * 1024
MAX_SCORE_STDIN_BYTES = 4 * 1024 * 1024
MAX_RESOURCE_BYTES = 64 * 1024 * 1024
MAX_RESOURCE_ENTRIES = 10000
FORMAT = "optpilot.docker.execution.v1"
EXECUTION_COUNT_METER = "docker_execution_count"


def closed(properties, required=None):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties) if required is None else required, "properties": properties}


def resource(kind):
    prefix = "blob" if kind == "File" else "directory"
    return closed({"class": {"const": kind},
                   "ref": {"type": "string", "pattern": "^" + prefix + r":sha256:[0-9a-f]{64}$"}})


INPUT_SCHEMA = closed({
    "source": resource("Directory"),
    "command": {"type": "array", "minItems": 1, "maxItems": 256,
                "items": {"type": "string", "maxLength": 16384, "pattern": "^[^\\u0000]*$"}},
    "stdin": {},
    "resources": {"type": "array", "maxItems": 128, "uniqueItems": True,
                  "items": {"oneOf": [resource("File"), resource("Directory")]}},
})
RESULT_SCHEMA = closed({
    "exit_code": {"type": ["integer", "null"]},
    "stdout": {"type": "string"}, "stderr": {"type": "string"},
    "stdout_bytes": {"type": "integer", "minimum": 0},
    "stderr_bytes": {"type": "integer", "minimum": 0},
    "stdout_truncated": {"type": "boolean"}, "stderr_truncated": {"type": "boolean"},
    "timed_out": {"type": "boolean"}, "cancelled": {"type": "boolean"},
    "launch_error": {"type": ["string", "null"]},
})
CONFIG_SCHEMA = closed({
    "state_dir": {"type": "string", "minLength": 1},
    "resource_store": {"type": "string", "minLength": 1},
    "image_id": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
    "docker_command": {"type": "string", "minLength": 1},
    "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
    "max_output_bytes": {"type": "integer", "minimum": 256, "maximum": 262144},
})
COUNT_CONFIG_SCHEMA = closed({**CONFIG_SCHEMA["properties"], "meter_execution_count": {"const": True}},
                             required=CONFIG_SCHEMA["required"])
HARD_CONFIG_SCHEMA = closed({**CONFIG_SCHEMA["properties"], "hard_wall_time": {"const": True}},
                            required=CONFIG_SCHEMA["required"])
ALL_CONFIG_SCHEMA = closed({**COUNT_CONFIG_SCHEMA["properties"], "hard_wall_time": {"const": True}},
                           required=CONFIG_SCHEMA["required"])


def score_config_schema(base):
    return closed({**base["properties"], "enable_score_inputs": {"const": True}}, required=base["required"])


def engine_config_schema(base):
    return closed({**base["properties"], "native_engine_reads": {"const": True}}, required=base["required"])


RPC_CONFIG_SCHEMA = engine_config_schema(score_config_schema(ALL_CONFIG_SCHEMA))
CLOCK_BASIS_SCHEMA = closed({
    "kind": {"const": "linux-kernel-realtime.v1"},
    "boot_id": {"type": "string", "pattern": r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"},
    "time_namespace": {"type": "integer", "minimum": 1},
})
_REQUEST_FIELDS = {
    "format": {"const": FORMAT}, "backend_id": {"type": "string", "minLength": 1},
    "image_id": CONFIG_SCHEMA["properties"]["image_id"],
    "implementation": {"type": "string"}, "worker_version": resource("File"),
    "input": INPUT_SCHEMA,
    "timeout_seconds": CONFIG_SCHEMA["properties"]["timeout_seconds"],
    "max_output_bytes": CONFIG_SCHEMA["properties"]["max_output_bytes"],
}
REQUEST_SCHEMA = closed({**_REQUEST_FIELDS, "deadline": {"type": "number"}}, required=list(_REQUEST_FIELDS))
COUNT_REQUEST_SCHEMA = closed({
    **REQUEST_SCHEMA["properties"],
    "execution_count_limits": closed({
        "admission": {"type": "number", "minimum": 1}, "hard": {"type": "number", "minimum": 1},
    }, required=[]),
}, required=REQUEST_SCHEMA["required"])


def score_request_schema(base):
    return closed({**base["properties"], "stdin_profile": {"const": "score"}}, required=base["required"])


def hard_request_schema(base, *, native=False):
    schema = closed({**base["properties"], "hard_deadline": {"type": "number"},
                     "hard_clock": CLOCK_BASIS_SCHEMA}, required=base["required"])
    schema["dependentRequired"] = {"hard_deadline": ["hard_clock"], "hard_clock": ["hard_deadline"]}
    if native:
        schema["properties"]["host_guard"] = {"const": "pid1-usr1.v1"}
        schema["dependentRequired"]["hard_deadline"].append("host_guard")
        schema["dependentRequired"]["host_guard"] = ["hard_deadline", "hard_clock"]
        schema["properties"]["procedure_channel"] = {"const": "isolated-stdio.v1"}
        schema["dependentRequired"]["procedure_channel"] = ["host_guard", "hard_deadline", "hard_clock"]
    return schema


def finite_deadline(value):
    """Require a finite Unix timestamp, including for integers accepted by JSON Schema."""
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except OverflowError:
        pass
    raise ValueError("The wall-time deadline must be a finite Unix timestamp.")


def hard_deadline_value(value):
    value = finite_deadline(value)
    if not 0 < value < 9223372036:
        raise ValueError("The hard deadline is outside the Linux absolute timer range.")
    return value


def admission_deadline(limits):
    """Parse the sole optional limit this provider can check at dispatch."""
    if limits is None:
        return None
    if type(limits) is list and not limits:
        return None
    if type(limits) is not list or len(limits) != 1:
        raise ValueError("Expected one wall_time_seconds admission deadline.")
    limit = limits[0]
    if (type(limit) is not dict or set(limit) != {"meter", "deadline", "enforcement"}
            or limit["meter"] != "wall_time_seconds" or limit["enforcement"] != "admission"):
        raise ValueError("Expected one wall_time_seconds admission deadline.")
    return finite_deadline(limit["deadline"])


def execution_limits(limits, *, meter_execution_count, hard_wall_time=False):
    if limits is None:
        return None, None, {}
    if type(limits) is not list:
        raise ValueError("Docker execution limits must be a list.")
    count, deadlines = {}, {}
    for applied in limits:
        if type(applied) is dict and applied.get("meter") == "wall_time_seconds":
            mode = applied.get("enforcement")
            if (set(applied) != {"meter", "enforcement", "deadline"} or mode not in ("admission", "hard")
                    or mode in deadlines or (mode == "hard" and not hard_wall_time)):
                raise ValueError("Unsupported or duplicate wall-time limit; hard enforcement requires a qualified deployment.")
            deadlines[mode] = (hard_deadline_value if mode == "hard" else finite_deadline)(applied["deadline"])
            continue
        if type(applied) is not dict or applied.get("meter") != EXECUTION_COUNT_METER or not meter_execution_count:
            raise ValueError("Unsupported Docker execution meter.")
        if set(applied) != {"meter", "enforcement", "limit"}:
            raise ValueError("Execution-count limits require meter, enforcement and limit.")
        mode, amount = applied["enforcement"], applied["limit"]
        if mode not in ("admission", "hard") or mode in count:
            raise ValueError("Each execution-count enforcement mode may be applied only once.")
        try:
            valid = type(amount) in (int, float) and math.isfinite(amount) and amount >= 1
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("Starting this container requires at least one execution.")
        count[mode] = amount
    return deadlines.get("admission"), deadlines.get("hard"), count


def checked(value, schema):
    """Validate finite, bounded, detached JSON rather than Python's bool/int aliases."""
    value = decode_json(encode_json(value, max_bytes=MAX_JSON), max_bytes=MAX_JSON)
    Draft202012Validator(schema).validate(value)
    return value
