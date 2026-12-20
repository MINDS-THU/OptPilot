"""Bounded local Adapter transport and explicit durable handler contracts.

An action's prepare callback is effect-free and returns its complete recoverable
native intent. execute may cause effects only after that intent and dispatch
state commit. A later attempt calls reconcile, never execute. Reconciliation
must query the original native identity or use native deduplication; this SDK
cannot turn an arbitrary Python callback into exactly-once external execution.

These are trusted provider components. Method schemas and revision identify the
handler contract; they do not authorize callers or provide a process sandbox.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io
import json
import math
import sys
import threading
from urllib.parse import urljoin

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import NoSuchResource

from ..definition_validation import _embedded_schema_errors, _schema_locations


DEFAULT_MAX_LINE_BYTES = 1024 * 1024
DEFAULT_MAX_STDERR_BYTES = 64 * 1024
_METHODS = frozenset({
    "describe", "open", "poll", "set_access", "submit_call", "inspect_call",
    "cancel_call", "advance", "extension", "close",
})
_OUTCOMES = frozenset({"ok", "unsupported", "rejected", "failed", "unconfirmed"})


class ProtocolError(ValueError):
    """Invalid or oversized transport data; no successful execution is inferred."""


def _bound(value, name, *, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def _text(value, name):
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"{name} must be a nonempty string.")
    return value


def _json_value(value):
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 64:
            raise ProtocolError("JSON nesting exceeds 64 levels.")
        if item is None or type(item) in (str, bool, int):
            continue
        if type(item) is float and math.isfinite(item):
            continue
        if type(item) is list:
            pending.extend((child, depth + 1) for child in item)
        elif type(item) is dict and all(type(key) is str for key in item):
            pending.extend((child, depth + 1) for child in item.values())
        else:
            raise ProtocolError("Only finite JSON values and string object keys are allowed.")


def encode_json(value, *, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Canonical UTF-8 JSON, rejecting non-JSON Python values and oversized data."""
    _bound(max_bytes, "max_bytes")
    _json_value(value)
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    try:
        for chunk in encoder.iterencode(value):
            output.extend(chunk.encode("utf-8"))
            if len(output) > max_bytes:
                raise ProtocolError("JSON exceeds the configured byte limit.")
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("Invalid or oversized JSON encoding.") from error
    return bytes(output)


def decode_json(data, *, max_bytes=DEFAULT_MAX_LINE_BYTES):
    """Strict JSON: duplicate keys, NaN, overflow, invalid UTF-8 and depth fail."""
    _bound(max_bytes, "max_bytes")
    if not isinstance(data, bytes) or len(data) > max_bytes:
        raise ProtocolError("JSON input must be bytes within the configured byte limit.")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ProtocolError("Duplicate JSON object key.")
            value[key] = item
        return value

    def constant(_):
        raise ProtocolError("Non-finite JSON number.")

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        _json_value(value)
        return value
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("Invalid JSON input.") from error


def validate_request(request):
    if type(request) is not dict or set(request) != {"id", "method", "params"}:
        raise ProtocolError("A request contains exactly id, method and params.")
    _text(request["id"], "Request id")
    _text(request["method"], "Request method")
    _json_value(request)
    return request


def validate_result(result):
    if type(result) is not dict or set(result) - {"outcome", "value", "error"}:
        raise ProtocolError("A MethodResult contains only outcome, value and error.")
    if result.get("outcome") not in _OUTCOMES:
        raise ProtocolError("Invalid MethodResult outcome.")
    if result["outcome"] == "ok":
        if "value" not in result or "error" in result:
            raise ProtocolError("An ok result requires value and forbids error.")
    else:
        error = result.get("error")
        if type(error) is not dict or set(error) != {"code", "message", "details"}:
            raise ProtocolError("A non-ok result requires a complete MethodError.")
        _text(error["code"], "MethodError.code")
        if not isinstance(error["message"], str):
            raise ProtocolError("MethodError.message must be a string.")
    _json_value(result)
    return result


def error_result(outcome, code, message):
    return {"outcome": outcome, "error": {"code": code, "message": message, "details": None}}


def _deny_retrieval(uri):
    raise NoSuchResource(ref=uri)


def _validator(schema):
    schema = decode_json(encode_json(schema))
    if next(_embedded_schema_errors(schema), None) is not None:
        raise ValueError("Method contract contains an invalid JSON Schema 2020-12 declaration.")
    registry = Registry(retrieve=_deny_retrieval)
    validator = Draft202012Validator(schema, registry=registry)
    # Reject unavailable references before any effect, even in an unused branch.
    from referencing.jsonschema import DRAFT202012

    resolver = registry.resolver_with_root(DRAFT202012.create_resource(schema))
    try:
        for node, _, base in _schema_locations(schema):
            if isinstance(node, dict):
                for keyword in ("$ref", "$dynamicRef"):
                    if keyword in node:
                        resolver.lookup(urljoin(base, node[keyword]))
    except Exception as error:
        raise ValueError("Method schema references must resolve within the supplied schema.") from error
    return validator


@dataclass(frozen=True)
class Method:
    """Use read() for effect-free queries or action() with explicit reconciliation.

    Callbacks receive detached request dictionaries. Action callbacks also receive
    detached native intent. Every callback returns a MethodResult except prepare,
    which returns JSON intent. revision must change when handler semantics change;
    the journal's provider binding also fixes the deployed implementation/runtime.
    """

    revision: str
    params_schema: object
    value_schema: object
    mode: str
    invoke: object
    prepare: object = None
    reconcile: object = None

    @classmethod
    def read(cls, *, revision, params_schema, value_schema, read):
        return cls(revision, params_schema, value_schema, "read", read)

    @classmethod
    def action(cls, *, revision, params_schema, value_schema, prepare, execute, reconcile):
        return cls(revision, params_schema, value_schema, "action", execute, prepare, reconcile)

    def __post_init__(self):
        _text(self.revision, "Method revision")
        if self.mode not in ("read", "action") or not callable(self.invoke):
            raise ValueError("A Method requires a read or action handler.")
        if self.mode == "action" and not all(callable(item) for item in (self.prepare, self.reconcile)):
            raise ValueError("Actions require effect-free prepare and explicit reconcile callbacks.")
        if self.mode == "read" and (self.prepare is not None or self.reconcile is not None):
            raise ValueError("Read methods cannot have action callbacks.")
        # Keep private copies so author-side mutation cannot change admitted contracts.
        object.__setattr__(self, "_params", _validator(self.params_schema))
        object.__setattr__(self, "_value", _validator(self.value_schema))

    def contract(self):
        return decode_json(encode_json({"revision": self.revision, "mode": self.mode,
            "params_schema": self._params.schema, "value_schema": self._value.schema}))


class Dispatcher:
    """Dispatch through a provider journal; methods do not get Core store access."""

    def __init__(self, journal, methods, *, max_line_bytes=DEFAULT_MAX_LINE_BYTES, diagnostic=None):
        self.journal = journal
        self.methods = dict(methods)
        if any(name not in _METHODS or not isinstance(method, Method) for name, method in self.methods.items()):
            raise ValueError("Register only article Adapter method names with explicit Method contracts.")
        self.max_line_bytes = _bound(max_line_bytes, "max_line_bytes", minimum=256)
        if self.max_line_bytes > journal.max_bytes:
            raise ValueError("The journal byte limit must cover the transport byte limit.")
        for method in self.methods.values():
            encode_json(method.contract(), max_bytes=journal.max_bytes)
        self.diagnostic = diagnostic or (lambda text: None)

    def _copy(self, value):
        return decode_json(encode_json(value, max_bytes=self.journal.max_bytes), max_bytes=self.journal.max_bytes)

    def _response(self, request_id, result):
        response = {"id": request_id, **result}
        encode_json(response, max_bytes=self.max_line_bytes - 1)
        return response

    def dispatch(self, request):
        """One parsed request. A transport loss never changes a saved terminal result."""
        from .journal import JournalConflict

        request = self._copy(validate_request(request))
        encode_json(request, max_bytes=self.max_line_bytes - 1)
        # A frame can fit while its ID leaves no room for an error response.
        # Reject that transport configuration before admitting or causing effects.
        self._response(request["id"], error_result("unconfirmed", "processing_unconfirmed",
            "The original method result requires reconciliation."))
        method = self.methods.get(request["method"])
        contract = {"mode": "unsupported"} if method is None else method.contract()
        try:
            with self.journal.claim(request, contract) as entry:
                snapshot = entry.snapshot()
                if snapshot["terminal"] is not None:
                    return self._response(request["id"], snapshot["terminal"])
                if method is None:
                    result = error_result("unsupported", "unsupported", "This Adapter method is not supported.")
                else:
                    try:
                        method._params.validate(request["params"])
                    except Exception:
                        result = error_result("rejected", "invalid_params", "Parameters do not match the method schema.")
                    else:
                        result = self._invoke(entry, method, request)
                # Bound the full envelope before freezing its terminal result.
                try:
                    self._response(request["id"], result)
                except ProtocolError:
                    result = error_result("unconfirmed", "result_too_large", "Method result exceeds the transport limit.")
                entry.save_result(result)
                return self._response(request["id"], result)
        except JournalConflict:
            return self._response(request["id"], error_result(
                "rejected", "identity_conflict", "Request identity is already bound to different content."))
        except TimeoutError:
            return self._response(request["id"], error_result(
                "unconfirmed", "request_in_progress", "The original request is still being processed."))

    def _invoke(self, entry, method, request):
        snapshot = entry.snapshot()
        if method.mode == "action" and snapshot["phase"] == "accepted":
            try:
                intent = self._copy(method.prepare(self._copy(request)))
                entry.save_intent(intent)
            except Exception as error:
                self.diagnostic(f"prepare failed: {type(error).__name__}\n")
                return error_result("rejected", "prepare_failed", "The effect-free preparation failed.")
            snapshot = entry.snapshot()
        first_dispatch = snapshot["phase"] != "dispatched"
        entry.mark_dispatched()
        try:
            if method.mode == "read":
                result = method.invoke(self._copy(request))
            elif first_dispatch:
                result = method.invoke(self._copy(request), self._copy(snapshot["intent"]))
            else:
                result = method.reconcile(self._copy(request), self._copy(snapshot["intent"]))
            result = self._copy(validate_result(result))
            if "value" in result:
                method._value.validate(result["value"])
        except Exception as error:
            self.diagnostic(f"method remains unconfirmed: {type(error).__name__}\n")
            return error_result("unconfirmed", "processing_unconfirmed", "The original method result requires reconciliation.")
        return result


class _Diagnostics(io.TextIOBase):
    """A total process-output budget; excess diagnostic bytes are discarded."""

    def __init__(self, stream, limit):
        self.stream, self.remaining = stream, limit
        self.lock = threading.Lock()

    def write(self, value):
        with self.lock:
            data = str(value).encode("utf-8", "replace")[:self.remaining]
            if data:
                self.stream.write(data)
                self.stream.flush()
                self.remaining -= len(data)
        return len(value)

    def flush(self):
        with self.lock:
            self.stream.flush()


def serve(journal, methods, *, stdin=None, stdout=None, stderr=None,
          max_line_bytes=DEFAULT_MAX_LINE_BYTES, max_stderr_bytes=DEFAULT_MAX_STDERR_BYTES,
          workers=4, max_in_flight=16):
    """Own a process's stdio and serve article JSONL envelopes until EOF.

    Streams are binary. Invalid framing closes the input with exit code 2, rather
    than inventing an ID for malformed JSON. Callback prints go to bounded stderr.
    Output failure returns 1; already committed terminal results survive. The
    caller should use ``raise SystemExit(serve(...))`` in its Adapter entry point.
    This function is a process entry point, not an embeddable stdio redirector.
    """
    _bound(max_line_bytes, "max_line_bytes", minimum=256)
    _bound(max_stderr_bytes, "max_stderr_bytes", minimum=0)
    _bound(workers, "workers")
    _bound(max_in_flight, "max_in_flight")
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    stderr = sys.stderr.buffer if stderr is None else stderr
    diagnostics = _Diagnostics(stderr, max_stderr_bytes)
    dispatcher = Dispatcher(journal, methods, max_line_bytes=max_line_bytes, diagnostic=diagnostics.write)
    output_lock = threading.Lock()
    slots = threading.Semaphore(max_in_flight)
    failed = threading.Event()

    def complete(request):
        try:
            response = dispatcher.dispatch(request)
            data = encode_json(response, max_bytes=max_line_bytes - 1) + b"\n"
            with output_lock:
                stdout.write(data)
                stdout.flush()
        except BaseException as error:
            failed.set()
            diagnostics.write(f"request processing stopped: {type(error).__name__}\n")
        finally:
            slots.release()

    invalid = False
    with redirect_stdout(diagnostics), redirect_stderr(diagnostics), ThreadPoolExecutor(max_workers=workers) as pool:
        while not failed.is_set():
            slots.acquire()
            try:
                line = stdin.readline(max_line_bytes + 1)
                if not line:
                    slots.release()
                    break
                if len(line) > max_line_bytes or not line.endswith(b"\n"):
                    raise ProtocolError("Oversized or unterminated JSON line.")
                request = validate_request(decode_json(line, max_bytes=max_line_bytes))
            except (ProtocolError, OSError) as error:
                diagnostics.write(f"invalid request line: {type(error).__name__}\n")
                invalid = True
                slots.release()
                break
            pool.submit(complete, request)
    return 2 if invalid else (1 if failed.is_set() else 0)
