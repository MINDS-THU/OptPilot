"""Fixed JSON tools over the isolated, durable local Docker execution provider.

The operator fixes every tool's source, command and schemas at deployment. Tool
arguments are JSON data, never resource grants or commands. Preparation does
not execute tools. Native state and costs remain owned by DockerExecutionBackend;
the outer journal binds each original submission to its tool and validated value.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys

from jsonschema import ValidationError

from ._content_identity import request_digest
from ._docker_execution_contract import CONFIG_SCHEMA, EXECUTION_COUNT_METER, INPUT_SCHEMA, MAX_JSON, checked, closed
from ._docker_execution_journal import Journal, SubmissionConflict
from ._evaluation_executions import _schema, _value
from .docker_execution_backend import DockerExecutionBackend
from .sdk.protocol import decode_json, encode_json


FORMAT = "optpilot.docker-tool.v1"
_PROGRAM = closed({key: INPUT_SCHEMA["properties"][key] for key in ("source", "command")})
_TOOL = closed({"program": _PROGRAM, "arguments_schema": {"type": ["object", "boolean"]},
                "result_schema": {"type": ["object", "boolean"]}})
TOOL_CONFIG_SCHEMA = closed({**CONFIG_SCHEMA["properties"],
    "meter_execution_count": {"type": "boolean"},
    "tools": {"type": "object", "minProperties": 1, "maxProperties": 128,
              "propertyNames": {"type": "string", "minLength": 1, "maxLength": 128, "pattern": r"^[^\u0000]+$"},
              "additionalProperties": _TOOL}})


class DockerToolBackend:
    """Operator-fixed tools with no network, credentials or extra file grants.

    ``program`` has the FunctionRef shape (source and command). The tool receives
    one JSON object ``{"arguments": ...}`` on stdin and returns one JSON value on
    stdout. Its fixed image and source are trusted tool dependencies; the caller
    cannot choose another entrypoint, grant files or change the deployment.
    """

    def __init__(self, state_dir, *, resource_store, image_id, tools, docker_command="docker",
                 timeout_seconds=30, max_output_bytes=65536, meter_execution_count=False):
        if type(meter_execution_count) is not bool:
            raise ValueError("meter_execution_count must be a boolean.")
        catalog = checked(tools, TOOL_CONFIG_SCHEMA["properties"]["tools"])
        for name, tool in catalog.items():
            if not tool["program"]["command"][0]:
                raise ValueError("A fixed tool command must have an executable.")
            for field in ("arguments_schema", "result_schema"):
                _schema(tool[field], f"Tool {name}.{field}")
        self.directory = Path(state_dir).expanduser().absolute()
        self.resource_store = Path(resource_store).expanduser().absolute()
        self.execution = DockerExecutionBackend(self.directory / "native", resource_store=self.resource_store,
            image_id=image_id, docker_command=docker_command, timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes, meter_execution_count=meter_execution_count)
        self.config = checked({**self.execution.config, "state_dir": str(self.directory),
                               "meter_execution_count": meter_execution_count, "tools": catalog}, TOOL_CONFIG_SCHEMA)
        self.tools = self.config["tools"]
        self.tool_versions = {name: "docker-tool:sha256:" + request_digest(tool) for name, tool in self.tools.items()}
        self.implementation = "docker-tool-provider:sha256:" + hashlib.sha256(
            Path(__file__).read_bytes() + self.execution.implementation.encode()).hexdigest()
        self.journal = Journal(self.directory, {"format": FORMAT, "config": self.config,
            "implementation": self.implementation, "execution_backend_id": self.execution.backend_id})
        self.backend_id = self.journal.identity
        self._input_schema = closed({"tool": {"enum": list(self.tools)}, "arguments": {}})
        self._request_schema = closed({"format": {"const": FORMAT}, "backend_id": {"const": self.backend_id},
            "implementation": {"const": self.implementation}, "tool": {"enum": list(self.tools)},
            "tool_version": {"type": "string"}, "arguments": {}, "execution": self.execution.describe()["request_schema"]})

    def isolation_profile(self):
        """Describe this concrete provider; schema-only backends cannot assert it."""
        return {"format": "optpilot.fixed-json-tools.v1", "image_id": self.config["image_id"],
                "tool_versions": dict(self.tool_versions), "network": "none", "credentials": False,
                "additional_resource_grants": False, "caller_selects_command": False}

    def describe(self):
        return checked({"backend_id": self.backend_id, "config_schema": TOOL_CONFIG_SCHEMA,
            "input_schema": self._input_schema, "request_schema": self._request_schema, "result_schema": True,
            "tools": {name: {field: tool[field] for field in ("arguments_schema", "result_schema")}
                      for name, tool in self.tools.items()}, "meters": self.execution.describe()["meters"]}, {})

    def open(self, config=None, credentials=None):
        if credentials not in (None, {}):
            raise ValueError("Fixed JSON tools accept no credentials.")
        if config is not None and checked(config, TOOL_CONFIG_SCHEMA) != self.config:
            raise SubmissionConflict("Fixed tool deployment configuration differs.")
        return self.describe()

    def binding(self, store):
        binding = self.execution.binding(store)
        binding["adapter"]["command"] = [sys.executable, "-m", "optpilot.docker_tool_backend"]
        binding["config"] = checked(self.config, TOOL_CONFIG_SCHEMA)
        return binding

    def prepare(self, input, limits=None):
        return {"ready": False, "issues": ["This fixed-tool provider requires prepare_tool."],
                "versions": [self.implementation], "estimates": {}}

    def _input(self, name, arguments):
        value = checked({"tool": name, "arguments": arguments}, self._input_schema)
        tool = self.tools[value["tool"]]
        _value(value["arguments"], tool["arguments_schema"], "Tool arguments")
        return {**tool["program"], "stdin": {"arguments": value["arguments"]}, "resources": []}

    def prepare_tool(self, name, arguments, limits=None):
        versions = [self.implementation]
        try:
            native_input = self._input(name, arguments)
            prepared = self.execution.prepare(native_input, limits)
            versions.extend([self.tool_versions[name], *prepared["versions"]])
            if prepared["ready"]:
                prepared["request"] = {"format": FORMAT, "backend_id": self.backend_id,
                    "implementation": self.implementation, "tool": name, "tool_version": self.tool_versions[name],
                    "arguments": native_input["stdin"]["arguments"], "execution": prepared["request"]}
            prepared["versions"] = list(dict.fromkeys(versions))
            return prepared
        except (ValueError, TypeError, KeyError, RecursionError, ValidationError) as error:
            return {"ready": False, "issues": [str(error)], "versions": versions, "estimates": {}}

    def _request(self, request):
        value = checked(request, self._request_schema)
        if value["tool_version"] != self.tool_versions[value["tool"]]:
            raise SubmissionConflict("Prepared tool version differs from this fixed deployment.")
        expected = self._input(value["tool"], value["arguments"])
        native = self.execution._request(value["execution"])
        if native["input"] != expected:
            raise SubmissionConflict("Prepared tool source, command, arguments or resource grants changed.")
        return value

    def _job(self, submission, native_id=None):
        job = self.journal.read(submission)
        if job is None:
            raise ValueError("Unknown tool submission identity.")
        self._request(job["request"])
        native = self.execution.journal.read(submission)
        if native is not None and native["request"] != job["request"]["execution"]:
            raise SubmissionConflict("Original tool and native execution records differ.")
        if native_id is not None and (native is None or native["container_id"] != native_id):
            raise SubmissionConflict("Tool submission and native execution identities differ.")
        return job, native

    def _save_state(self, submission, job, state):
        job["status"] = state
        job["container_id"] = state.get("backend_execution_id")
        self.journal.save(submission, job)
        return state

    def submit(self, submission_id, request):
        request = self._request(request)
        with self.journal.lock(submission_id):
            job = self.journal.admit(submission_id, request, {"container_id": None, "result": None,
                "cancelled_before_submit": False,
                "status": {"status": "submitted", "uncertainty": True, "native": {"reason": "tool_admitted"}}})
            if job["cancelled_before_submit"]:
                return job["status"]
            self._job(submission_id)
            return self._save_state(submission_id, job, self.execution.submit(submission_id, request["execution"]))

    def inspect(self, submission_id, backend_execution_id=None):
        with self.journal.lock(submission_id):
            job, native = self._job(submission_id, backend_execution_id)
            if job["cancelled_before_submit"] or native is None:
                return job["status"]
            return self._save_state(submission_id, job, self.execution.inspect(submission_id, backend_execution_id))

    def _result(self, submission, job, raw):
        if raw["status"] != "available":
            return raw
        value = raw["value"]
        try:
            if (value["exit_code"] != 0 or value["timed_out"] or value["cancelled"] or value["launch_error"] is not None
                    or value["stdout_truncated"] or value["stderr_truncated"]):
                raise ValueError("Tool did not produce a complete successful result.")
            business = decode_json(value["stdout"].encode("utf-8"), max_bytes=self.config["max_output_bytes"])
            _value(business, self.tools[job["request"]["tool"]]["result_schema"], "Tool result")
            result = {"status": "available", "value": business, "usage": raw["usage"], "issues": []}
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
            result = {"status": "incomplete", "value": {"native_result": value}, "usage": raw["usage"], "issues": [str(error)]}
        job["result"] = result
        self.journal.save(submission, job, evidence=raw, kind="tool_result")
        return result

    def submission_result(self, submission_id):
        with self.journal.lock(submission_id):
            job, native = self._job(submission_id)
            if job["result"] is not None:
                return job["result"]
            if native is None:
                return {"status": "pending", "usage": [], "issues": ["Original tool dispatch is unconfirmed."]}
            return self._result(submission_id, job, self.execution.submission_result(submission_id))

    def results(self, backend_execution_id):
        submission = self.execution.journal.find(backend_execution_id)
        with self.journal.lock(submission):
            job, _ = self._job(submission, backend_execution_id)
            if job["result"] is not None:
                return job["result"]
            return self._result(submission, job, self.execution.results(backend_execution_id))

    def budget_usage(self, submission_id, backend_execution_id=None):
        """Forward count settlement: None means unknown, [] is confirmed zero."""
        with self.journal.lock(submission_id):
            if self.journal.read(submission_id) is None:
                return None
            job, native = self._job(submission_id, backend_execution_id)
            if job["cancelled_before_submit"]:
                return [] if self.config["meter_execution_count"] else None
            return None if native is None else self.execution.budget_usage(submission_id, backend_execution_id)

    def cancel(self, backend_execution_id):
        submission = self.execution.journal.find(backend_execution_id)
        with self.journal.lock(submission):
            self._job(submission, backend_execution_id)
            return self.execution.cancel(backend_execution_id)

    def final_usage(self, submission_id, backend_execution_id=None):
        """Return all stable terminal costs, or None while any acquisition is open."""
        with self.journal.lock(submission_id):
            if self.journal.read(submission_id) is None:
                return None
            job, native = self._job(submission_id, backend_execution_id)
            if job["cancelled_before_submit"]:
                return []
            if (native is None or native["status"]["uncertainty"]
                    or native["status"]["status"] not in ("succeeded", "failed", "cancelled", "rejected")):
                return None
            self.execution.submission_result(submission_id)
            stable = self.execution.journal.read(submission_id)["result"]
            if stable is None or stable["status"] == "pending":
                return None
            if self.config["meter_execution_count"]:
                confirmed = self.execution.budget_usage(submission_id, backend_execution_id)
                if confirmed is None:
                    return None
                recorded = [cost for cost in stable["usage"] if cost["meter"] == EXECUTION_COUNT_METER]
                if recorded and confirmed != recorded:
                    raise SubmissionConflict("Final tool execution count differs from the original native evidence.")
                if not recorded:
                    return [*stable["usage"], *confirmed]
            return stable["usage"]

    def _cancelled_before_dispatch(self, submission_id, job, native_id=None):
        job.update(cancelled_before_submit=True, result={"status": "unavailable", "usage": [],
            "issues": ["Tool cancelled before native dispatch."]})
        state = {"status": "cancelled", "uncertainty": False,
                 "native": {"reason": "cancelled_before_native_dispatch"}}
        if native_id is not None:
            state["backend_execution_id"] = native_id
        return self._save_state(submission_id, job, state)

    def cancel_submission(self, submission_id, request):
        request = self._request(request)
        with self.journal.lock(submission_id):
            job = self.journal.admit(submission_id, request, {"container_id": None, "result": None,
                "cancelled_before_submit": False,
                "status": {"status": "submitted", "uncertainty": True, "native": {"reason": "tool_admitted"}}})
            # The wrapper owns the delegate's submission namespace. Its own
            # durable tombstone prevents every future submit/recovery attempt.
            # Native admitted/staged phases prove no create intent escaped;
            # create_intent or later must retain uncertainty and reconcile.
            with self.execution.journal.lock(submission_id):
                job, native = self._job(submission_id)
                if job["cancelled_before_submit"]:
                    return job["status"]
                unsubmitted = native is None or (native["phase"] in ("admitted", "staged")
                    and native["container_id"] is None and native["native"] is None)
                if unsubmitted:
                    return self._cancelled_before_dispatch(submission_id, job)
            state = self.execution.inspect(submission_id)
            native_id = state.get("backend_execution_id")
            if (native["phase"] in ("create_intent", "created") and native_id is not None
                    and state["status"] == "accepted" and not state["uncertainty"]):
                # A verified created container plus no saved start intent proves
                # its payload never started. Keep the native ID as evidence;
                # the wrapper tombstone prevents its later start.
                return self._cancelled_before_dispatch(submission_id, job, native_id)
            if native_id is not None and state["status"] not in ("succeeded", "failed", "cancelled", "rejected"):
                self.execution.cancel(native_id)
                state = self.execution.inspect(submission_id, native_id)
            return self._save_state(submission_id, job, state)


def main():
    """JSON-line Adapter entrypoint for this concrete fixed-tool deployment."""
    backend = None
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_JSON + 2), b""):
        identity = None
        try:
            if len(line) > MAX_JSON + 1 or not line.endswith(b"\n"):
                return 2
            request = decode_json(line, max_bytes=MAX_JSON + 1)
            if type(request) is not dict or set(request) != {"id", "method", "params"}:
                raise ValueError("Invalid backend envelope.")
            identity = request["id"]
            if not isinstance(identity, str) or not identity or len(identity.encode()) > 512:
                return 2
            method, params = request["method"], request["params"]
            if method == "open":
                if type(params) is not dict or set(params) != {"config", "credentials"}:
                    raise ValueError("Invalid open parameters.")
                config = checked(params["config"], TOOL_CONFIG_SCHEMA)
                if backend is None:
                    backend = DockerToolBackend(**config)
                result = backend.open(**params)
            elif backend is not None and method in {"prepare_tool", "prepare", "submit", "inspect", "results", "cancel",
                                                    "submission_result", "cancel_submission", "budget_usage", "final_usage"}:
                if type(params) is not dict:
                    raise ValueError("Invalid method parameters.")
                result = getattr(backend, method)(**params)
            else:
                raise ValueError("Open a fixed-tool backend before calling methods.")
            response = {"id": identity, "result": {"outcome": "ok", "value": result}}
        except Exception:
            response = {"id": identity, "result": {"outcome": "unconfirmed", "error": {
                "code": "backend_unconfirmed", "message": "Fixed-tool request could not be confirmed."}}}
        sys.stdout.buffer.write(encode_json(response, max_bytes=MAX_JSON) + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
