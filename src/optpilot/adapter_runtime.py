"""Journaled Core-to-Adapter JSONL over trusted, already supplied local streams.

This POSIX transport owns the supplied pipe/socket descriptors exclusively. It
does not launch code, sandbox an Adapter, authenticate wire peers, authorize
business calls, or publish coordinator positions. Provider/deployment identity
is trusted launch metadata. A reconnect must supply the same fixed identity.

Every request already exists in the Core journal; its deployment and method
contract commit before the first byte. Transport failures mean unconfirmed,
never a fabricated failed business outcome. Late replies use durable identities,
not an unbounded in-memory collection of timed-out requests.
"""

from concurrent.futures import Future
from dataclasses import dataclass
import base64
import os
import queue
import select
import threading
from types import MappingProxyType

from ._adapter_transport_contracts import AdapterMethod, METHODS
from ._content_identity import request_digest
from ._evaluation_requests import _read_request, _reconcile_request, lookup_request, validate_method_result
from ._evaluation_store import IdentityConflict, finite_time, fixed_definition, get_run, json_copy, record_issue, text
from ._experiment_store import database, encode, transaction
from .sdk.protocol import DEFAULT_MAX_LINE_BYTES, ProtocolError, _bound, decode_json, encode_json, error_result


def received_receipt(store, journal_id):
    """Read the latest validated wire receipt, independently of record ingestion.

    received_at is wire arrival time. First ingestion must use its actual later
    time; only an existing record_ingestion receipt replays original positions.
    This receipt does not acknowledge any positions to the provider.
    """
    request = lookup_request(store, journal_id)
    receipt = request["progress"].get("adapter_transport", {}).get("received")
    if receipt is None:
        return None
    result = request["terminal"] or request["unconfirmed"]
    if result is None or request_digest(result) != receipt["result_digest"]:
        raise ValueError("Saved Adapter receipt disagrees with its method result.")
    return {**receipt, "journal_id": journal_id, "request_id": request["request_id"], "result": result}


@dataclass
class _Pending:
    journal_id: str
    future: Future
    timer: threading.Timer


class AdapterRuntime:
    """Concurrent, bounded transport for one trusted fixed provider deployment.

    Use submit with an already persisted adapter journal ID. The Future returns
    the decoded journal record, with terminal or unconfirmed method evidence.
    Exact concurrent submissions attach to one Future. The caller/backend owns
    process startup and termination; close only closes this transport's streams.
    Streams must have POSIX pipe/socket file descriptors, with no other readers,
    writers, or previously buffered data. No ambient program launcher is exposed.
    """

    def __init__(self, store, *, environment_version, provider_id, deployment, methods,
                 writer, reader, diagnostics=None, max_line_bytes=DEFAULT_MAX_LINE_BYTES,
                 max_diagnostic_bytes=64 * 1024, max_evidence_bytes=8192,
                 max_in_flight=64, max_protocol_issues=16, close_streams=True):
        if os.name != "posix":
            raise NotImplementedError("The current local Adapter transport requires POSIX descriptors.")
        self.store = store
        self.environment_version = text(environment_version, "environment_version")
        text(provider_id, "provider_id")
        if not isinstance(deployment, dict):
            raise ValueError("deployment must be the trusted fixed deployment JSON object.")
        self._binding = {"provider_id": provider_id, "deployment": decode_json(encode_json(deployment))}
        self._connect_environments = set()
        self.methods = MappingProxyType(dict(methods))
        if any(name not in METHODS or not isinstance(method, AdapterMethod) for name, method in self.methods.items()):
            raise ValueError("Every supported Adapter method needs an explicit AdapterMethod contract.")
        self.max_line_bytes = _bound(max_line_bytes, "max_line_bytes", minimum=256)
        self.max_evidence_bytes = _bound(max_evidence_bytes, "max_evidence_bytes", minimum=0)
        self.max_diagnostic_bytes = _bound(max_diagnostic_bytes, "max_diagnostic_bytes", minimum=0)
        self.max_in_flight = _bound(max_in_flight, "max_in_flight")
        self.max_protocol_issues = _bound(max_protocol_issues, "max_protocol_issues")
        for method in self.methods.values():
            encode_json(method.contract(), max_bytes=max_line_bytes)
        self._streams = [writer, reader] + ([] if diagnostics is None else [diagnostics])
        self._writer_fd, self._reader_fd = writer.fileno(), reader.fileno()
        self._diagnostic_fd = None if diagnostics is None else diagnostics.fileno()
        if len({stream.fileno() for stream in self._streams}) != len(self._streams):
            raise ValueError("Adapter transport requires distinct input, output and diagnostic descriptors.")
        self._writer_blocking = os.get_blocking(self._writer_fd)
        os.set_blocking(self._writer_fd, False)
        self._close_streams = close_streams
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pending = {}
        self._outgoing = queue.Queue(maxsize=max_in_flight)
        self._diagnostic_data = bytearray()
        self._protocol_issues = 0
        self._threads = []
        for target in (self._write_loop, self._read_loop, self._diagnostic_loop):
            if target == self._diagnostic_loop and diagnostics is None:
                continue
            thread = threading.Thread(target=target, daemon=True, name="optpilot-adapter-" + target.__name__)
            self._threads.append(thread)
            thread.start()

    @classmethod
    def from_process(cls, store, process, **kwargs):
        """Attach to an already launched trusted Popen with binary PIPE streams."""
        if process.stdin is None or process.stdout is None:
            raise ValueError("The supplied process needs stdin/stdout PIPE streams.")
        return cls(store, writer=process.stdin, reader=process.stdout, diagnostics=process.stderr, **kwargs)

    @property
    def binding(self):
        """A detached view of the fixed trusted launch identity."""
        return json_copy(self._binding)

    @property
    def diagnostics(self):
        """The bounded initial diagnostic bytes; excess bytes are still drained."""
        with self._lock:
            return bytes(self._diagnostic_data)

    @property
    def pending_count(self):
        with self._lock:
            return len(self._pending)

    def authorize_connect_environment(self, environment_version):
        """Allow a fixed connect Environment to share this provider's wire."""
        with database(self.store) as db:
            db.execute("BEGIN")
            original = fixed_definition(db, self.environment_version, "Environment")["spec"]
            connect = fixed_definition(db, environment_version, "Environment")["spec"]
            config = connect["config"]
            if (original["mode"] != "create" or connect["mode"] != "connect"
                    or not isinstance(config, dict) or set(config) != {"system_id"}
                    or any(connect[key] != original[key] for key in ("environment_interface", "implementation", "backends"))):
                raise ValueError("Connect requires the original callback implementation, interface and backend bindings.")
            system_id = text(config["system_id"], "system_id")
            owners = db.execute("""SELECT open_journal_id FROM evaluation_connections
                                   WHERE system_id=? AND environment_version=? AND termination_confirmed_at IS NULL""",
                                (system_id, self.environment_version)).fetchall()
            if len(owners) != 1:
                raise ValueError("Connect requires a single original local system with known history.")
            opened = _read_request(db, owners[0]["open_journal_id"])
            marker = opened["progress"].get("adapter_transport")
            if (opened["params"]["mode"] != "create" or opened["terminal"] is None
                    or not isinstance(marker, dict) or encode(marker.get("binding")) != encode(self.binding)
                    or marker.get("received", {}).get("result_digest") != request_digest(opened["terminal"])):
                raise ValueError("Connect system has no confirmed open receipt from this deployment.")
        with self._lock:
            self._connect_environments.add(environment_version)

    def supports_environment(self, environment_version):
        with self._lock:
            return environment_version == self.environment_version or environment_version in self._connect_environments

    def _check_request(self, request):
        if request["channel"] != "adapter" or not self.supports_environment(request["environment_version"]):
            raise ValueError("Request belongs to another channel or Environment.")
        method = self.methods.get(request["method"])
        if method is None:
            raise ValueError("No fixed method contract is available for this request.")
        method.params(request["method"], request["params"])
        if request["method"] not in ("describe", "open"):
            if request["connection_id"] is None or request["params"]["connection_id"] != request["connection_id"]:
                raise ValueError("Connection method must bind its exact saved logical connection.")
        return method

    def _pin(self, journal_id):
        conflict = None
        with database(self.store) as db, transaction(db):
            request = _read_request(db, journal_id)
            method = self._check_request(request)
            if request["method"] == "open":
                environment = fixed_definition(db, request["environment_version"], "Environment")["spec"]
                if (request["params"]["mode"] != environment["mode"]
                    or encode(request["params"]["config"]) != encode(environment["config"])):
                    raise ValueError("open mode/config must equal the selected fixed Environment.")
                interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
                if any(event not in interface["events"] for event in request["params"]["events"]):
                    raise ValueError("open events must be declared by the selected Environment Interface.")
            expected = {"version": 1, "binding": self.binding, "contract": method.contract()}
            wire = {"id": request["request_id"], "method": request["method"], "params": request["params"]}
            frame = encode_json(wire, max_bytes=self.max_line_bytes - 1) + b"\n"
            previous = request["progress"].get("adapter_transport")
            starts_work = request["method"] in ("open", "submit_call", "advance", "extension") or (
                request["method"] == "set_access" and request["params"]["active"])
            if previous is None and starts_work and request["evaluation_run_id"] is not None:
                run = get_run(db, request["evaluation_run_id"])
                if run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                    raise ValueError("Evaluation activity has ended; fresh Adapter work cannot be dispatched.")
            if previous is None and request["terminal"] is not None:
                raise ValueError("Terminal request has no transport binding; retroactive provider adoption is unsupported.")
            if previous is not None and any(encode(previous.get(key)) != encode(value) for key, value in expected.items()):
                issue = record_issue(db, "adapter_transport_identity_conflict", {
                    "journal_id": journal_id, "original": previous, "attempted": expected,
                }, evaluation_run_id=request["evaluation_run_id"])
                conflict = IdentityConflict("Adapter deployment or method contract is already fixed.", issue_id=issue)
            elif request["connection_id"] is not None:
                connection = db.execute("SELECT open_journal_id FROM evaluation_connections WHERE connection_id=?",
                                        (request["connection_id"],)).fetchone()
                opened = _read_request(db, connection["open_journal_id"])
                original = opened["progress"].get("adapter_transport")
                if original is None or original.get("received") is None:
                    raise ValueError("Connection has no validated Adapter wire receipt; implicit adoption is unsupported.")
                if opened["terminal"] is None or original["received"]["result_digest"] != request_digest(opened["terminal"]):
                    raise ValueError("Connection open receipt disagrees with its fixed terminal method result.")
                if encode(original["binding"]) != encode(self.binding):
                    issue = record_issue(db, "adapter_transport_identity_conflict", {
                        "journal_id": journal_id, "open_journal_id": opened["journal_id"],
                        "original_binding": original["binding"], "attempted_binding": self.binding,
                    }, evaluation_run_id=request["evaluation_run_id"])
                    conflict = IdentityConflict("Connection belongs to another fixed Adapter deployment.", issue_id=issue)
            if conflict is None and previous is None:
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                           (encode({**request["progress"], "adapter_transport": expected}), journal_id))
                request = _read_request(db, journal_id)
        if conflict is not None:
            raise conflict
        return request, frame

    def submit(self, journal_id, *, timeout=30):
        """Persist deployment binding before queuing bytes; reuse original IDs."""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < float("inf"):
            raise ValueError("timeout must be finite and positive.")
        request, frame = self._pin(journal_id)
        identity = request["request_id"]
        with self._lock:
            if request["terminal"] is not None:
                future = Future()
                future.set_result(request)
                return future
            if identity in self._pending:
                return self._pending[identity].future
            if self._stop.is_set():
                future = Future()
                future.set_result(self._unconfirmed(journal_id, "transport_closed", "Adapter transport is closed."))
                return future
            if len(self._pending) >= self.max_in_flight or self._outgoing.full():
                raise ValueError("Adapter transport has reached its bounded in-flight capacity.")
            future = Future()
            # Local Future cancellation cannot prove that the durable method
            # intent has not reached the provider or undo external effects.
            future.set_running_or_notify_cancel()
            timer = threading.Timer(timeout, self._timeout, args=(identity, future))
            timer.daemon = True
            self._pending[identity] = _Pending(journal_id, future, timer)
            self._outgoing.put_nowait((identity, future, frame))
            timer.start()
            return future

    def _unconfirmed(self, journal_id, code, message, *, issue_id=None):
        result = error_result("unconfirmed", code, message)
        if issue_id is not None:
            result["error"]["details"] = {"issue_id": issue_id}
        with database(self.store) as db, transaction(db):
            old = _read_request(db, journal_id)
            if old["terminal"] is not None:
                return old
            # A local transport observation must not replace an actual wire
            # receipt, including a confirmed partial value in unconfirmed.
            if old["progress"].get("adapter_transport", {}).get("received") is not None:
                return old
            record, _ = _reconcile_request(db, journal_id, result)
            return record

    def _complete(self, identity, *, record=None, code=None, message=None, issue_id=None, expected=None):
        with self._lock:
            if expected is not None and (identity not in self._pending or self._pending[identity].future is not expected):
                return
            pending = self._pending.pop(identity, None)
        if pending is None:
            return
        pending.timer.cancel()
        try:
            if record is None:
                record = self._unconfirmed(pending.journal_id, code, message, issue_id=issue_id)
        except Exception as error:
            if not pending.future.done():
                pending.future.set_exception(error)
        else:
            if not pending.future.done():
                pending.future.set_result(record)

    def _timeout(self, identity, future):
        self._complete(identity, code="transport_timeout", message="Adapter reply is unconfirmed; reconcile the original request ID.",
                       expected=future)

    def _stop_transport(self, code, message):
        with self._lock:
            self._stop.set()
            pending = tuple(self._pending)
        for identity in pending:
            self._complete(identity, code=code, message=message)

    def _issue(self, reason, raw=b"", *, request=None):
        evidence = {"reason": reason, "environment_version": self.environment_version,
                    "provider_id": self.binding["provider_id"], "captured_bytes": len(raw),
                    "prefix_base64": base64.b64encode(raw[:self.max_evidence_bytes]).decode("ascii"),
                    "prefix_truncated": len(raw) > self.max_evidence_bytes}
        if request is not None:
            evidence["journal_id"] = request["journal_id"]
        with database(self.store) as db, transaction(db):
            identifier = record_issue(db, "adapter_transport_protocol", evidence,
                                     evaluation_run_id=None if request is None else request["evaluation_run_id"])
        self._protocol_issues += 1
        if self._protocol_issues >= self.max_protocol_issues:
            self._stop_transport("transport_protocol", "Too many invalid Adapter replies; original requests remain unconfirmed.")
        return identifier

    def _receive(self, raw):
        arrival = finite_time()
        try:
            response = decode_json(raw, max_bytes=self.max_line_bytes)
            if not isinstance(response, dict) or not isinstance(response.get("id"), str) or not response["id"]:
                raise ProtocolError("Adapter reply needs its original nonempty id.")
        except (TypeError, ValueError, RecursionError):
            self._issue("Malformed JSONL Adapter response.", raw)
            self._stop_transport("transport_protocol", "Malformed Adapter framing; original results remain unconfirmed.")
            return
        identity = response["id"]
        with database(self.store) as db:
            row = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND request_id=?", (identity,)).fetchone()
            request = None if row is None else _read_request(db, row["journal_id"])
        marker = None if request is None else request["progress"].get("adapter_transport")
        if (request is None or marker is None or not self.supports_environment(request["environment_version"])
            or encode(marker.get("binding")) != encode(self.binding)):
            self._issue("Reply ID does not belong to this fixed provider's journaled request.", raw)
            return
        try:
            method = self._check_request(request)
            if encode(marker["contract"]) != encode(method.contract()):
                raise ValueError("Reply method contract differs from this runtime.")
            result = validate_method_result({key: value for key, value in response.items() if key != "id"})
            if "value" in result:
                method.value(request["method"], result["value"], request["params"])
        except Exception as error:
            issue = self._issue("Invalid method response: " + type(error).__name__, raw, request=request)
            self._complete(identity, code="transport_protocol", message="Adapter reply does not satisfy the fixed method contract.", issue_id=issue)
            return
        with database(self.store) as db, transaction(db):
            original = _read_request(db, request["journal_id"])
            record, _ = _reconcile_request(db, request["journal_id"], result, at=arrival)
            if original["terminal"] is None:
                progress = record["progress"]
                progress["adapter_transport"] = {**progress["adapter_transport"],
                    "received": {"received_at": arrival, "result_digest": request_digest(result)}}
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                           (encode(progress), request["journal_id"]))
                record = _read_request(db, request["journal_id"])
        # _reconcile_request has durably recorded any conflicting duplicate.
        # Its original terminal result stays authoritative for this Future.
        self._complete(identity, record=record)

    def _read_loop(self):
        buffer = bytearray()
        try:
            while not self._stop.is_set():
                if not select.select([self._reader_fd], [], [], 0.05)[0]:
                    continue
                chunk = os.read(self._reader_fd, min(65536, self.max_line_bytes + 1 - len(buffer)))
                if not chunk:
                    if buffer:
                        self._issue("Unterminated Adapter response at EOF.", bytes(buffer))
                    self._stop_transport("transport_eof", "Adapter disconnected; reconcile original request identities.")
                    return
                buffer.extend(chunk)
                while b"\n" in buffer and not self._stop.is_set():
                    offset = buffer.index(b"\n") + 1
                    raw = bytes(buffer[:offset])
                    del buffer[:offset]
                    if len(raw) > self.max_line_bytes:
                        self._issue("Oversized Adapter response.", raw)
                        self._stop_transport("transport_protocol", "Adapter response exceeds its byte limit; original results remain unconfirmed.")
                        return
                    self._receive(raw)
                if len(buffer) >= self.max_line_bytes:
                    self._issue("Oversized Adapter response prefix.", bytes(buffer))
                    self._stop_transport("transport_protocol", "Adapter response exceeds its byte limit; original results remain unconfirmed.")
                    return
        except Exception as error:
            if not self._stop.is_set():
                try:
                    self._issue("Adapter receive stopped: " + type(error).__name__, bytes(buffer))
                finally:
                    self._stop_transport("transport_read", "Adapter receive failed; original results remain unconfirmed.")

    def _write_loop(self):
        try:
            while not self._stop.is_set():
                try:
                    identity, future, frame = self._outgoing.get(timeout=0.05)
                except queue.Empty:
                    continue
                with self._lock:
                    if identity not in self._pending or self._pending[identity].future is not future:
                        continue
                    journal_id = self._pending[identity].journal_id
                original = lookup_request(self.store, journal_id)
                if original["terminal"] is not None:
                    self._complete(identity, record=original)
                    continue
                offset = 0
                # Once a frame begins, complete it even if its local waiter
                # times out; abandoning its suffix would corrupt other IDs.
                while offset < len(frame) and not self._stop.is_set():
                    if not select.select([], [self._writer_fd], [], 0.05)[1]:
                        continue
                    try:
                        count = os.write(self._writer_fd, frame[offset:offset + 65536])
                    except BlockingIOError:
                        continue
                    if count <= 0:
                        raise OSError("Adapter input stopped accepting bytes.")
                    offset += count
        except Exception:
            self._stop_transport("transport_write", "Adapter send failed; reconcile the original request identities.")

    def _diagnostic_loop(self):
        try:
            while not self._stop.is_set():
                if not select.select([self._diagnostic_fd], [], [], 0.05)[0]:
                    continue
                chunk = os.read(self._diagnostic_fd, 65536)
                if not chunk:
                    return
                with self._lock:
                    remaining = self.max_diagnostic_bytes - len(self._diagnostic_data)
                    self._diagnostic_data.extend(chunk[:remaining])
        except OSError:
            return

    def close(self):
        """Resolve pending waiters as unconfirmed; never cancel remote effects."""
        self._stop_transport("transport_closed", "Adapter transport closed; original requests remain available for reconciliation.")
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1)
        if self._close_streams:
            for stream in self._streams:
                stream.close()
        else:
            os.set_blocking(self._writer_fd, self._writer_blocking)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


__all__ = ["AdapterMethod", "AdapterRuntime", "received_receipt"]
