"""Private native formats for the isolated duplex Candidate backend."""

from ._docker_execution_contract import closed, engine_config_schema, resource


FORMAT = "optpilot.candidate.docker.v1"
CAPS_SCHEMA = closed({
    "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400},
    "max_line_bytes": {"type": "integer", "minimum": 256, "maximum": 1048576},
    "max_stderr_bytes": {"type": "integer", "minimum": 256, "maximum": 262144},
    "max_messages": {"type": "integer", "minimum": 1, "maximum": 100000},
    "max_journal_bytes": {"type": "integer", "minimum": 1024, "maximum": 67108864},
})
CONFIG_SCHEMA = closed({"state_dir": {"type": "string", "minLength": 1}, "resource_store": {"type": "string", "minLength": 1},
    "docker_command": {"type": "string", "minLength": 1}, "image_id": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
    **CAPS_SCHEMA["properties"]})
NATIVE_CONFIG_SCHEMA = engine_config_schema(CONFIG_SCHEMA)
COUNT_CONFIG_SCHEMA = closed({**CONFIG_SCHEMA["properties"], "meter_execution_count": {"const": True}},
                             required=CONFIG_SCHEMA["required"])
COUNT_NATIVE_CONFIG_SCHEMA = engine_config_schema(COUNT_CONFIG_SCHEMA)
PROGRAM_SCHEMA = closed({"source": resource("Directory"),
    "command": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string", "maxLength": 16384, "pattern": "^[^\\u0000]*$"}},
    "options_schema": {"type": ["object", "boolean"]}})
INPUT_SCHEMA = closed({"program": PROGRAM_SCHEMA, "start": {"type": "object"}, "sdk": resource("Directory"),
    "resources": {"type": "array", "maxItems": 128, "uniqueItems": True,
                  "items": {"oneOf": [resource("File"), resource("Directory")]}}})
REQUEST_SCHEMA = closed({"format": {"const": FORMAT}, "backend_id": {"type": "string", "minLength": 1},
    "image_id": CONFIG_SCHEMA["properties"]["image_id"], "implementation": {"type": "string"},
    "input": INPUT_SCHEMA, "caps": CAPS_SCHEMA})
COUNT_REQUEST_SCHEMA = closed({**REQUEST_SCHEMA["properties"], "execution_count_limits": closed({
    "admission": {"type": "number", "minimum": 1}, "hard": {"type": "number", "minimum": 1}}, required=[])},
    required=REQUEST_SCHEMA["required"])
RESULT_SCHEMA = closed({"exit_code": {"type": ["integer", "null"]}, "stderr": {"type": "string"},
    "stderr_bytes": {"type": "integer", "minimum": 0}, "stderr_truncated": {"type": "boolean"},
    "protocol_error": {"type": ["string", "null"]}, "cancelled": {"type": "boolean"}})
