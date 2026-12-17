"""Run trusted SimCraft worlds with request-driven OptPilot policies.

The in-process bridge is also usable as a standalone Study support file.
Project loading and Core registration are optional and import the SDK lazily.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping

from jsonschema import Draft202012Validator
from referencing import Registry

SCHEMA = "https://optpilot.io/schemas/definition-v1.schema.json"


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"), ensure_ascii=False)


def _copy(value):
    return json.loads(_json(value))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _validator(schema):
    Draft202012Validator.check_schema(schema)
    # Explicitly offline, including during validation of inputs with nested refs.
    return Draft202012Validator(schema, registry=Registry())


def _finite_seconds(value):
    # JSON booleans must not become a one-second clock or budget.
    return type(value) in (float, int) and math.isfinite(value)


def describe(model):
    """Export a definition envelope, keeping deployment metadata outside spec."""
    spec = model.INTERFACE
    interface = {"$schema": SCHEMA, "kind": "EnvironmentInterface", "spec": spec}
    binding = model.BINDING
    if not isinstance(binding, dict) or binding.get("unit") != "s" or binding.get("entrypoint") != "build":
        raise ValueError("Expected a build entrypoint and a clock in seconds")
    horizon = binding.get("horizon")
    if not _finite_seconds(horizon) or horizon <= 0:
        raise ValueError("Expected a positive finite simulation horizon")
    if not isinstance(spec, dict) or not isinstance(spec.get("operations"), dict):
        raise ValueError("Expected public operations")
    ops, events = spec["operations"], spec.get("events")
    if ops:
        if not isinstance(binding.get("gateway"), str) or not binding["gateway"].strip():
            raise ValueError("Expected a decision gateway for public operations")
    elif "gateway" in binding or binding.get("operations") != []:
        raise ValueError("An observation-only model requires operations: [] and no gateway")
    if "operations" in binding:
        names = binding["operations"]
        if ("operation" in binding or not isinstance(names, list)
                or not all(isinstance(name, str) and name.strip() for name in names)
                or len(names) != len(ops) or set(names) != set(ops)):
            raise ValueError("Bind the public operations exactly once")
    else:
        operation = binding.get("operation")
        if not isinstance(operation, str) or set(ops) != {operation}:
            raise ValueError("Expected one bound operation")
        if not isinstance(events, dict) or len(events) != 1:
            raise ValueError("Expected a single public completion event")
    if not isinstance(events, dict) or not events:
        raise ValueError("Expected public completion events")
    for op in ops.values():
        if (not isinstance(op, dict) or op.get("call_mode") != "on_request"
                or not {"request_data_schema", "arguments_schema", "result_schema"} <= op.keys()):
            raise ValueError("Expected on_request operations with request, arguments and result schemas")
    for event in events.values():
        if not isinstance(event, dict) or "schema" not in event:
            raise ValueError("Expected a schema for every public event")
    if "event_sources" in binding:
        sources = binding["event_sources"]
        if (not isinstance(sources, dict) or sources.keys() != events.keys()
                or any(not isinstance(v, str) or len(v.split(".")) != 2 or not all(v.split(".")) for v in sources.values())
                or len(set(sources.values())) != len(events)):
            raise ValueError("Each event must bind to one distinct session.port in event_sources")
    Draft202012Validator.check_schema(model.INITIAL_SCHEMA)
    if __package__:
        from .definition_validation import validate_definition_document

        checked = validate_definition_document(interface)
        if not checked.valid:
            raise ValueError(checked.to_dict())
    return _copy({"interface": interface, "binding": binding, "initial_schema": model.INITIAL_SCHEMA})


class _Contract:
    """Identical checks for the in-process runner and the durable Callback provider."""

    def __init__(self, model):
        self.document = describe(model)
        self.binding = self.document["binding"]
        self.routed = "operations" in self.binding
        self.horizon = self.binding["horizon"]
        self.initial = _validator(self.document["initial_schema"])
        spec = self.document["interface"]["spec"]
        self.operations = {
            name: tuple(_validator(op[key]) for key in ("request_data_schema", "arguments_schema", "result_schema"))
            for name, op in spec["operations"].items()
        }
        self.events = {name: _validator(event["schema"]) for name, event in spec["events"].items()}

    def boundary(self, boundary, previous, target):
        if not _finite_seconds(boundary.time) or not previous <= boundary.time <= target:
            raise ValueError("SimCraft clock diverged")
        request = boundary.request
        if request is None:
            if boundary.status != "reached" or boundary.time != target:
                raise RuntimeError("SimCraft did not reach its declared horizon or requested target")
            return None
        if boundary.status != "decision":
            raise RuntimeError("Unexpected SimCraft decision boundary")
        if not self.operations or request.component_id != self.binding["gateway"]:
            raise ValueError("Unexpected decision gateway")
        if self.routed:
            context = request.context
            operation = context.get("operation") if isinstance(context, dict) else None
            if not isinstance(operation, str) or operation not in self.operations:
                raise ValueError("Unknown operation in SimCraft decision context")
        else:
            operation = self.binding["operation"]
        data = _copy(request.observation)
        self.operations[operation][0].validate(data)
        return {"operation": operation, "data": data}

    def reply(self, operation, action):
        # The accepted action is also the immediate acknowledgement.
        _, arguments, result = self.operations[operation]
        reply = _copy(action)
        arguments.validate(reply)
        result.validate(reply)
        return reply

    def finish(self, value):
        completed = _copy(value)
        if not isinstance(completed, dict) or not isinstance(completed.get("events"), list):
            raise ValueError("Expected a completed SimCraft result with an events array")
        for row in completed["events"]:
            if self.routed:
                if (not isinstance(row, dict) or set(row) != {"event", "data"}
                        or not isinstance(row["event"], str) or row["event"] not in self.events):
                    raise ValueError("Expected a declared event and data")
                self.events[row["event"]].validate(row["data"])
            else:
                next(iter(self.events.values())).validate(row)
        return completed


def run(model, initial, decide, *, timeout=60, limit=100000):
    """Run one world with a callable or an operation-to-callable mapping.

    Each policy receives only a JSON copy of its operation's public observation.
    This budget is checked at each boundary. The OptPilot worker's process
    timeout remains responsible for interrupting non-returning trusted code.
    """
    if not _finite_seconds(timeout) or timeout <= 0 or type(limit) is not int or limit < 1:
        raise ValueError("Invalid time or decision budget")
    deadline = time.monotonic() + timeout

    def check_time():
        if time.monotonic() >= deadline:
            raise TimeoutError("SimCraft policy exceeded its wall-clock budget")

    contract = _Contract(model)
    if contract.routed:
        if (not isinstance(decide, Mapping) or decide.keys() != contract.operations.keys()
                or not all(callable(policy) for policy in decide.values())):
            raise ValueError("Provide one policy per bound operation")
        policies = dict(decide)
    else:
        if not callable(decide):
            raise ValueError("Provide a callable policy")
        policies = {contract.binding["operation"]: decide}
    initial = _copy(initial)
    contract.initial.validate(initial)
    check_time()
    runtime = model.build(initial, external=True)
    history = []
    previous = 0
    try:
        while True:
            check_time()
            boundary = runtime.advance(contract.horizon)
            check_time()
            request = contract.boundary(boundary, previous, contract.horizon)
            previous = boundary.time
            if request is None:
                break
            if len(history) >= limit:
                raise RuntimeError("SimCraft decision limit exceeded")
            operation = request["operation"]
            digest = _digest(request["data"])
            check_time()
            action = policies[operation](request["data"])
            check_time()
            reply = contract.reply(operation, action)
            check_time()
            runtime.respond(boundary.request.request_id, _copy(reply))
            row = {"at": boundary.time, "action": reply, "observation_sha256": digest}
            if contract.routed:
                row["operation"] = operation
            history.append(row)
        completed = contract.finish(model.finish(runtime))
        check_time()
        key = "operations" if contract.routed else "operation"
        return {**completed, "decisions": history, key: contract.binding[key],
                "contract_sha256": _digest(contract.document)}
    finally:
        runtime.close()


def load_project(directory):
    """Context manager for a trusted workbench.json project. Executes Python."""
    from ._simcraft_project import load_project as load

    return load(directory)


def register_project(directory, store, *, files=(), name="simcraft"):
    """Import a trusted project as immutable Core definitions and a Callback host resolution."""
    from ._simcraft_project import register_project as register

    return register(directory, store, files=files, name=name)
