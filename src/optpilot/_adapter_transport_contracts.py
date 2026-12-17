"""Offline schemas plus the closed article Adapter method wire shapes."""

from dataclasses import dataclass

from ._evaluation_records import (
    _boolean, _boundary, _choice, _description, _integer, _shape, _snapshot,
    validate_message_envelope,
)
from ._evaluation_store import finite_time, text
from .sdk.protocol import _validator, decode_json, encode_json


METHODS = frozenset({"describe", "open", "poll", "set_access", "submit_call", "inspect_call",
                     "cancel_call", "advance", "extension", "close"})


@dataclass(frozen=True)
class AdapterMethod:
    """A trusted, fixed method contract; no callbacks or executable code.

    The article's complete wire shape is always checked as well. These schemas
    supply the selected Adapter's config/control/extension constraints. References
    must resolve offline before any dispatch. A revision identifies the contract.
    """

    params_schema: object
    value_schema: object
    revision: str = "v1"

    def __post_init__(self):
        text(self.revision, "method revision")
        object.__setattr__(self, "_params", _validator(self.params_schema))
        object.__setattr__(self, "_value", _validator(self.value_schema))

    def contract(self):
        return decode_json(encode_json({"revision": self.revision, "params_schema": self._params.schema,
                                       "value_schema": self._value.schema}))

    def params(self, method, value):
        validate_params(method, value)
        try:
            self._params.validate(value)
        except Exception as error:
            raise ValueError("Adapter parameters do not satisfy the fixed method schema.") from error

    def value(self, method, value, params):
        validate_value(method, value, params)
        try:
            self._value.validate(value)
        except Exception as error:
            raise ValueError("Adapter value does not satisfy the fixed method schema.") from error


def validate_params(method, value):
    if method == "describe":
        if value is not None:
            raise ValueError("describe params must be null.")
        return
    fields = {
        "open": ("mode", "config", "initial", "events"),
        "poll": ("connection_id", "after", "limit"),
        "set_access": ("connection_id", "assignment_id", "expected_revision", "active", "control"),
        "submit_call": ("connection_id", "assignment_id", "revision", "message"),
        "inspect_call": ("connection_id", "call_id"),
        "cancel_call": ("connection_id", "call_id", "cancel_id"),
        "advance": ("connection_id", "until"),
        "extension": ("connection_id", "name", "arguments"),
        "close": ("connection_id", "action"),
    }
    _shape(value, fields[method], label=method + " params")
    for key in ("connection_id", "assignment_id", "call_id", "cancel_id"):
        if key in value:
            text(value[key], key)
    if method == "open":
        _choice(value["mode"], ("create", "connect"), "open mode")
        if value["mode"] == "connect" and value["initial"] is not None:
            raise ValueError("connect requires initial:null.")
        if not isinstance(value["events"], list) or any(not isinstance(item, str) for item in value["events"]):
            raise ValueError("open events must be an array of strings.")
    elif method == "poll":
        if value["after"] is not None and not isinstance(value["after"], str):
            raise ValueError("poll after must be a string or null.")
        _integer(value["limit"], 1, "poll limit")
    elif method == "set_access":
        _integer(value["expected_revision"], 0, "expected_revision")
        _boolean(value["active"], "active")
    elif method == "submit_call":
        _integer(value["revision"], 0, "revision")
        message = validate_message_envelope(value["message"])
        if message["payload"]["type"] != "call":
            raise ValueError("submit_call requires a call MessageEnvelope.")
    elif method == "advance":
        until = value["until"]
        if isinstance(until, dict) and set(until) == {"seconds"}:
            if until["seconds"] is None or finite_time(until["seconds"]) <= 0:
                raise ValueError("advance seconds must be positive.")
        elif isinstance(until, dict) and set(until) == {"from_system_time", "to_system_time"}:
            start, end = until["from_system_time"], until["to_system_time"]
            if start is None or end is None or finite_time(start) >= finite_time(end):
                raise ValueError("Exact advance requires strictly increasing finite system times.")
        elif not isinstance(until, dict) or set(until) != {"next_event"} or until["next_event"] is not True:
            raise ValueError("advance until must contain seconds, next_event:true, or exact system times.")
    elif method == "extension":
        _choice(value["name"], ("snapshot", "restore", "fork", "coherent_snapshot", "simultaneous_requests", "atomic_calls"),
                "extension name")
    elif method == "close":
        _choice(value["action"], ("disconnect", "terminate"), "close action")


def validate_value(method, value, params):
    if method == "describe":
        _description(value)
    elif method == "open":
        _shape(value, ("system_id", "connection_id", "coordinator_id", "clock_mode", "boundary"), label="SystemSession")
        for key in ("system_id", "connection_id", "coordinator_id"):
            text(value[key], key)
        _choice(value["clock_mode"], ("external", "autonomous"), "clock_mode")
        _boundary(value["boundary"])
    elif method == "poll":
        _shape(value, ("messages", "cursor", "gap", "boundary"), label="poll result")
        if not isinstance(value["messages"], list) or len(value["messages"]) > params["limit"]:
            raise ValueError("poll messages must be an array within the requested limit.")
        for message in value["messages"]:
            validate_message_envelope(message)
        if not isinstance(value["cursor"], str):
            raise ValueError("poll cursor must be a string.")
        _boolean(value["gap"], "gap")
        _boundary(value["boundary"])
    elif method == "set_access":
        _shape(value, ("assignment_id", "revision", "active", "boundary"), label="set_access result")
        text(value["assignment_id"], "assignment_id")
        _integer(value["revision"], 0, "revision")
        _boolean(value["active"], "active")
        _boundary(value["boundary"])
    elif method in ("submit_call", "inspect_call"):
        _snapshot(value)
    elif method == "cancel_call":
        _shape(value, ("accepted", "snapshot"), label="cancel_call result")
        _boolean(value["accepted"], "accepted")
        _snapshot(value["snapshot"])
    elif method == "advance":
        _boundary(value)
    elif method == "close":
        _shape(value, ("disconnected", "terminated"), label="close result")
        _boolean(value["disconnected"], "disconnected")
        _boolean(value["terminated"], "terminated")
