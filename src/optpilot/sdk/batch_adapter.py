"""One-operation durable batch Adapter with an explicitly trusted broker.

The provider never reads the Core database. Its outbox cursor and sender
sequence are not Core record positions. Only acknowledge() supplies committed
coordinator receipts, over a trusted internal boundary separate from the public
Adapter methods. Call/control state survives transport and provider restart.
"""

from __future__ import annotations

import time
from uuid import uuid4

from jsonschema.exceptions import ValidationError

from .._adapter_transport_contracts import validate_params, validate_value
from .._evaluation_records import _boundary, _shape, _snapshot, validate_message_envelope
from ._batch_store import BatchConflict, Store, decode, encode, evidence
from .journal import RequestJournal
from .protocol import Dispatcher, Method, _validator, error_result


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_RANK = {"submitted": 0, "accepted": 1, "running": 2}
_FIELDS = {
    "open": ("mode", "config", "initial", "events"),
    "poll": ("connection_id", "after", "limit"),
    "set_access": ("connection_id", "assignment_id", "expected_revision", "active", "control"),
    "submit_call": ("connection_id", "assignment_id", "revision", "message"),
    "inspect_call": ("connection_id", "call_id"),
    "cancel_call": ("connection_id", "call_id", "cancel_id"),
    "close": ("connection_id", "action"),
}


def _text(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(name + " must be a nonempty string.")
    return value


def _copy(value):
    return decode(encode(value))


def _ok(value):
    return {"outcome": "ok", "value": value}


class BatchAdapter:
    """Create-only, autonomous, null-control batch service for trusted callers.

    broker.submit(intent) must durably resume the SAME stable submission;
    broker.inspect(intent) only reconciles an existing native intent, and
    broker.cancel(intent,cancel_id) must deduplicate that cancellation.
    They return CallSnapshot / {accepted,snapshot}, never a new effect identity.
    The constructor's deployment fixes the broker implementation and runtime.
    Use dispatcher with sdk.serve(); process bootstrap is owned by the caller.
    """

    def __init__(self, state_dir, *, deployment, coordinator_id, operation, arguments_schema,
                 result_schema, initialization_schema, config, broker):
        if not isinstance(deployment, dict):
            raise ValueError("deployment must be a fixed JSON object.")
        self.coordinator_id = _text(coordinator_id, "coordinator_id")
        self.operation = _text(operation, "operation")
        self.config, self.broker = _copy(config), broker
        self.arguments = _validator(arguments_schema)
        self.results = _validator(result_schema)
        self.initials = _validator(initialization_schema)
        binding = {"format": "optpilot.batch-adapter.v1", "deployment": _copy(deployment),
                   "coordinator_id": coordinator_id, "operation": operation, "config": self.config,
                   "arguments_schema": arguments_schema, "result_schema": result_schema,
                   "initialization_schema": initialization_schema}
        self.store = Store(state_dir, binding)
        self.provider_id = self.store.identity
        self.journal = RequestJournal(self.store.directory / "requests.sqlite3", provider_id=self.provider_id,
                                      binding=binding)
        self.store.initialized()
        self.methods = {"describe": Method.read(revision="batch-v1", params_schema={"type": "null"},
            value_schema={"type": "object"}, read=lambda request: _ok(self.describe()))}
        for name, fields in _FIELDS.items():
            params = {"type": "object", "required": list(fields), "additionalProperties": False,
                      "properties": {field: {} for field in fields}}
            if name == "poll":
                method = Method.read(revision="batch-v1", params_schema=params, value_schema={"type": "object"},
                                     read=lambda request: self._handle(request, None, False))
            else:
                method = Method.action(revision="batch-v1", params_schema=params, value_schema={"type": "object"},
                    prepare=self._prepare, execute=lambda request, intent: self._handle(request, intent, False),
                    reconcile=lambda request, intent: self._handle(request, intent, True))
            self.methods[name] = method
        # Dispatcher durably returns unsupported for advance/extension.
        self.dispatcher = Dispatcher(self.journal, self.methods)

    def describe(self):
        return {"configuration_schema": {"const": _copy(self.config)},
                "initialization_schema": _copy(self.initials.schema), "control_schema": {"type": "null"},
                "open_modes": ["create"], "cancel_call": True, "extensions": {}}

    def _prepare(self, request):
        validate_params(request["method"], request["params"])
        intent = _copy(request)
        if request["method"] == "open":
            intent["system_id"] = "batch-system-" + uuid4().hex
            intent["connection_id"] = "batch-connection-" + uuid4().hex
            intent["sender_id"] = "batch-sender-" + uuid4().hex
        return intent

    def _handle(self, request, intent, recovering):
        try:
            validate_params(request["method"], request["params"])
            result = getattr(self, "_" + request["method"])(request, intent, recovering)
            if "value" in result:
                validate_value(request["method"], result["value"], request["params"])
            return result
        except (ValueError, ValidationError) as error:
            with self.store.database(write=True) as db:
                evidence(db, "request_rejected", {"request": request, "reason": str(error)})
            return error_result("rejected", "identity_conflict" if isinstance(error, BatchConflict) else "invalid_request", str(error))

    def _session(self, db, connection_id):
        row = db.execute("SELECT * FROM sessions WHERE connection_id=?", (_text(connection_id, "connection_id"),)).fetchone()
        if row is None:
            raise ValueError("Unknown batch connection.")
        return row

    def _cursor(self, connection_id, offset):
        return "batch:" + self.provider_id + ":" + connection_id + ":" + str(offset)

    def _offset(self, session, cursor):
        prefix = self._cursor(session["connection_id"], "")
        if not isinstance(cursor, str) or not cursor.startswith(prefix):
            raise ValueError("Cursor belongs to another provider or connection.")
        value = cursor[len(prefix):]
        if not value.isascii() or not value.isdigit() or len(value) > 18 or str(int(value)) != value:
            raise ValueError("Malformed batch cursor.")
        offset = int(value)
        if offset > self._outbox_end(session):
            raise ValueError("Cursor exceeds this connection's retained outbox.")
        return offset

    def session_metadata(self, connection_id):
        """Trusted bootstrap metadata; not extra fields in SystemSession."""
        with self.store.database() as db:
            session = self._session(db, connection_id)
            return {"provider_id": self.provider_id, "connection_id": connection_id,
                    "system_id": session["system_id"], "coordinator_id": self.coordinator_id,
                    "sender_id": session["sender_id"], "cursor": self._cursor(connection_id, self._outbox_end(session))}

    def outbox_prefix(self, connection_id, cursor=None):
        """Read retained original envelopes for trusted receipt verification."""
        with self.store.database() as db:
            session = self._session(db, connection_id)
            end = self._outbox_end(session) if cursor is None else self._offset(session, cursor)
            return [decode(row[0]) for row in db.execute("SELECT envelope FROM outbox WHERE connection_id=? AND offset<=? ORDER BY offset",
                                                       (self._outbox_connection(db, connection_id), end))]

    def _outbox_connection(self, db, connection_id):
        return connection_id

    def _outbox_end(self, session):
        return session["next_offset"] - 1

    def _open(self, request, intent, recovering):
        params = request["params"]
        if params["mode"] != "create" or params["events"]:
            return error_result("unsupported", "unsupported", "Only create with no business event subscriptions is supported.")
        if encode(params["config"]) != encode(self.config):
            raise BatchConflict("Environment config differs from the fixed batch deployment.")
        self.initials.validate(params["initial"])
        with self.store.database(write=True) as db:
            old = db.execute("SELECT session FROM sessions WHERE open_request=?", (request["id"],)).fetchone()
            if old is not None:
                return _ok(decode(old[0]))
            session = {"system_id": intent["system_id"], "connection_id": intent["connection_id"],
                       "coordinator_id": self.coordinator_id, "clock_mode": "autonomous",
                       "boundary": {"position": 0, "wall_time": time.time(), "system_time": None}}
            db.execute("INSERT INTO sessions(connection_id,system_id,open_request,initial,session,sender_id) VALUES(?,?,?,?,?,?)",
                       (session["connection_id"], session["system_id"], request["id"], encode(params["initial"]), encode(session), intent["sender_id"]))
            return _ok(session)

    def _emit(self, db, connection_id, key, *, payload=None, envelope=None):
        old = db.execute("SELECT envelope FROM outbox WHERE connection_id=? AND emission_key=?", (connection_id, key)).fetchone()
        if old is not None:
            return decode(old[0])
        session = self._session(db, connection_id)
        if envelope is None:
            envelope = {"message_id": "batch-message-" + uuid4().hex, "sender_id": session["sender_id"],
                        "system_id": session["system_id"], "sequence": session["next_sequence"], "system_time": None, "payload": payload}
            db.execute("UPDATE sessions SET next_sequence=next_sequence+1 WHERE connection_id=?", (connection_id,))
        envelope = validate_message_envelope(envelope)
        prior = db.execute("SELECT envelope FROM outbox WHERE message_id=? OR (sender_id=? AND sequence=?)",
                           (envelope["message_id"], envelope["sender_id"], envelope["sequence"])).fetchone()
        if prior is not None:
            raise BatchConflict("Outbox message or sender sequence is already bound.")
        db.execute("INSERT INTO outbox(connection_id,offset,message_id,sender_id,sequence,envelope,emission_key) VALUES(?,?,?,?,?,?,?)",
                   (connection_id, session["next_offset"], envelope["message_id"], envelope["sender_id"], envelope["sequence"], encode(envelope), key))
        db.execute("UPDATE sessions SET next_offset=next_offset+1 WHERE connection_id=?", (connection_id,))
        return envelope

    def acknowledge(self, receipt):
        """Accept an exact prefix verified by the trusted Core coordinator.

        receipt_id is its committed Core poll journal identity. New empty polls
        have new receipt identities; repeating one cannot refresh a control cut.
        """
        receipt = _copy(receipt)
        _shape(receipt, ("receipt_id", "provider_id", "system_id", "connection_id", "cursor", "boundary", "messages"), label="coordinator receipt")
        _text(receipt["receipt_id"], "receipt_id")
        _boundary(receipt["boundary"])
        if receipt["boundary"]["system_time"] is not None or receipt["boundary"]["wall_time"] > time.time():
            raise ValueError("A batch receipt requires a committed wall clock and system_time:null.")
        with self.store.database(write=True) as db:
            old = db.execute("SELECT value FROM receipts WHERE receipt_id=?", (receipt["receipt_id"],)).fetchone()
            if old is not None:
                if old[0] != encode(receipt):
                    raise BatchConflict("Coordinator receipt identity is already fixed.")
                return decode(old[0])
            session = self._session(db, receipt["connection_id"])
            if receipt["provider_id"] != self.provider_id or receipt["system_id"] != session["system_id"]:
                raise BatchConflict("Coordinator receipt targets another provider/system.")
            offset = self._offset(session, receipt["cursor"])
            previous = db.execute("SELECT offset,boundary FROM receipts WHERE connection_id=? ORDER BY generation DESC LIMIT 1",
                                  (receipt["connection_id"],)).fetchone()
            previous_boundary = decode(session["session"])["boundary"] if previous is None else decode(previous["boundary"])
            if ((previous is not None and offset < previous["offset"])
                or any(receipt["boundary"][key] < previous_boundary[key] for key in ("position", "wall_time"))):
                raise ValueError("A new coordinator receipt cannot rewind the confirmed cursor or boundary.")
            outbox = self._outbox_connection(db, receipt["connection_id"])
            rows = db.execute("SELECT * FROM outbox WHERE connection_id=? AND offset<=? ORDER BY offset", (outbox, offset)).fetchall()
            if not isinstance(receipt["messages"], list) or len(receipt["messages"]) != len(rows):
                raise ValueError("Receipt must cover the exact complete outbox prefix.")
            positions = set()
            for row, item in zip(rows, receipt["messages"]):
                _shape(item, ("message_id", "sender_id", "sequence", "position"), label="message receipt")
                if any(item[key] != row[key] for key in ("message_id", "sender_id", "sequence")) or type(item["sequence"]) is not int:
                    raise BatchConflict("Receipt message identity differs from the retained envelope.")
                if type(item["position"]) is not int or not 1 <= item["position"] <= receipt["boundary"]["position"]:
                    raise ValueError("Receipt position must be inside its confirmed boundary.")
                if item["position"] in positions:
                    raise BatchConflict("Distinct messages cannot share one Core record position.")
                positions.add(item["position"])
                if row["record_position"] is not None and row["record_position"] != item["position"]:
                    raise BatchConflict("A message's original Core record position cannot change.")
                db.execute("UPDATE outbox SET record_position=? WHERE connection_id=? AND offset=?",
                           (item["position"], outbox, row["offset"]))
            db.execute("INSERT INTO receipts(receipt_id,connection_id,offset,boundary,value) VALUES(?,?,?,?,?)",
                       (receipt["receipt_id"], receipt["connection_id"], offset, encode(receipt["boundary"]), encode(receipt)))
            return receipt

    def _set_access(self, request, intent, recovering):
        params = request["params"]
        if params["control"] is not None:
            return error_result("unsupported", "unsupported", "The batch Adapter only supports control:null.")
        with self.store.database(write=True) as db:
            session = self._session(db, params["connection_id"])
            change = db.execute("SELECT * FROM control_changes WHERE request_id=?", (request["id"],)).fetchone()
            if change is None:
                if (session["disconnected"] or session["terminating"]) and params["active"]:
                    raise ValueError("Closed or terminating connections cannot acquire control.")
                control = db.execute("SELECT * FROM controls WHERE assignment_id=?", (params["assignment_id"],)).fetchone()
                if control is not None and (control["connection_id"] != params["connection_id"] or control["control"] != encode(params["control"])):
                    raise BatchConflict("Assignment belongs to another connection or native control.")
                if control is not None and control["pending_request"] is not None:
                    return error_result("unconfirmed", "control_pending", "The prior control transition requires its original receipt.")
                revision = 0 if control is None else control["revision"]
                if params["expected_revision"] != revision:
                    raise BatchConflict("Control expected_revision is stale.")
                generation = db.execute("SELECT COALESCE(MAX(generation),0) FROM receipts").fetchone()[0]
                revision += 1
                if control is None:
                    db.execute("INSERT INTO controls VALUES(?,?,?,?,?,?)", (params["assignment_id"], params["connection_id"], revision,
                               int(params["active"]), encode(params["control"]), request["id"]))
                else:
                    db.execute("UPDATE controls SET revision=?,active=?,pending_request=? WHERE assignment_id=?",
                               (revision, int(params["active"]), request["id"], params["assignment_id"]))
                db.execute("INSERT INTO control_changes VALUES(?,?,?,?,?,?,?,?,NULL)", (request["id"], params["assignment_id"], encode(params),
                           revision, int(params["active"]), session["next_offset"] - 1, generation, time.time()))
                change = db.execute("SELECT * FROM control_changes WHERE request_id=?", (request["id"],)).fetchone()
            elif change["params"] != encode(params):
                raise BatchConflict("Control request content differs from its original transition.")
            if change["result"] is not None:
                return _ok(decode(change["result"]))
            candidates = db.execute("SELECT * FROM receipts WHERE connection_id=? AND generation>? AND offset>=? ORDER BY generation",
                                    (params["connection_id"], change["after_generation"], change["required_offset"]))
            receipt = next((row for row in candidates if decode(row["boundary"])["wall_time"] >= change["transition_at"]), None)
            if receipt is None:
                result = error_result("unconfirmed", "control_boundary_pending", "Control changed; its post-transition Core receipt is still required.")
                result["error"]["details"] = {"cursor": self._cursor(params["connection_id"], change["required_offset"])}
                return result
            value = {"assignment_id": params["assignment_id"], "revision": change["revision"], "active": bool(change["active"]),
                     "boundary": decode(receipt["boundary"])}
            db.execute("UPDATE control_changes SET result=? WHERE request_id=?", (encode(value), request["id"]))
            db.execute("UPDATE controls SET pending_request=NULL WHERE assignment_id=? AND pending_request=?", (params["assignment_id"], request["id"]))
            return _ok(value)

    def _call(self, db, connection_id, call_id):
        row = db.execute("SELECT * FROM calls WHERE call_id=?", (_text(call_id, "call_id"),)).fetchone()
        if row is None or row["connection_id"] != connection_id:
            raise ValueError("Call does not belong to this connection.")
        return row

    def _rejected(self, call_id, code, message):
        return {"call_id": call_id, "status": "rejected", "uncertainty": False, "uncertain_about": [], "result_status": "unavailable",
                "error": {"code": code, "message": message, "details": None}}

    def _submit_call(self, request, intent, recovering):
        params = request["params"]
        envelope = validate_message_envelope(params["message"])
        body, call_id = envelope["payload"], envelope["payload"]["call_id"]
        with self.store.call_lock(call_id):
            with self.store.database(write=True) as db:
                session = self._session(db, params["connection_id"])
                old = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
                if old is not None:
                    if old["original"] != encode(params):
                        raise BatchConflict("Call identity is bound to another original envelope or authorization.")
                    if old["intent"] is None:
                        return _ok(decode(old["state"]))
                else:
                    if envelope["system_id"] != session["system_id"] or envelope["sender_id"] == session["sender_id"]:
                        raise ValueError("Submitted message must belong to this system's distinct Core sender.")
                    rejection = None
                    control = db.execute("SELECT * FROM controls WHERE assignment_id=?", (params["assignment_id"],)).fetchone()
                    if (session["disconnected"] or session["terminating"] or control is None or not control["active"]
                        or control["connection_id"] != params["connection_id"] or control["revision"] != params["revision"]
                        or control["pending_request"] is not None):
                        rejection = self._rejected(call_id, "reply_permission_revoked", "Current confirmed control does not authorize this new call.")
                    elif body["operation"] != self.operation or "request_id" in body:
                        rejection = self._rejected(call_id, "forbidden", "Only the fixed proactive batch operation is supported.")
                    else:
                        try:
                            self.arguments.validate(body["arguments"])
                        except Exception:
                            rejection = self._rejected(call_id, "invalid_arguments", "Arguments do not satisfy the fixed operation schema.")
                    state = rejection or {"call_id": call_id, "status": "accepted", "uncertainty": False, "uncertain_about": [], "result_status": "pending"}
                    native = None if rejection else {"provider_id": self.provider_id, "system_id": session["system_id"],
                        "connection_id": params["connection_id"], "call_id": call_id, "assignment_id": params["assignment_id"],
                        "revision": params["revision"], "message": envelope, "initial": decode(session["initial"]),
                        "config": self.config, "submission_id": "batch:" + self.provider_id + ":" + call_id}
                    db.execute("INSERT INTO calls(call_id,connection_id,original,intent,state) VALUES(?,?,?,?,?)",
                               (call_id, params["connection_id"], encode(params), None if native is None else encode(native), encode(state)))
                    self._emit(db, params["connection_id"], call_id + ":submission", envelope=envelope)
                    self._emit(db, params["connection_id"], call_id + ":admission", payload={"type": "call_status", "snapshot": state})
                    if rejection:
                        return _ok(state)
            return self._broker_observe(params["connection_id"], call_id, "submit")

    def _observe(self, connection_id, call_id, snapshot):
        with self.store.database(write=True) as db:
            row = self._call(db, connection_id, call_id)
            old = decode(row["state"])
            evidence(db, "broker_observation", {"call_id": call_id, "snapshot": snapshot})
            try:
                _snapshot(snapshot)
                if snapshot["call_id"] != call_id:
                    raise BatchConflict("Broker snapshot targets another call.")
                if old["status"] in _TERMINAL and snapshot["status"] in _TERMINAL and old["status"] != snapshot["status"]:
                    raise BatchConflict("Broker changed a confirmed terminal call status.")
                if old["result_status"] == "available" and snapshot["status"] in ("rejected", "failed", "cancelled"):
                    raise BatchConflict("Broker non-success contradicts an acquired successful result.")
                if old["status"] in ("rejected", "failed", "cancelled") and snapshot["result_status"] == "available":
                    raise BatchConflict("Broker acquired value contradicts confirmed non-success.")
                current = _copy(snapshot)
                regresses = _RANK.get(snapshot["status"], 3) < _RANK.get(old["status"], 3)
                if old["status"] in _TERMINAL or regresses:
                    current["status"] = old["status"]
                if regresses:
                    current["uncertain_about"] = list(dict.fromkeys([*old["uncertain_about"], *current["uncertain_about"]]))
                    current["uncertainty"] = bool(current["uncertain_about"])
                if current["result_status"] == "available":
                    try:
                        self.results.validate(current["result"])
                    except Exception:
                        current.pop("result")
                        current.update(result_status="incomplete", error={"code": "protocol_error", "message": "Broker business result does not satisfy the fixed schema.", "details": None})
                if old["result_status"] == "available":
                    if current["result_status"] == "available" and encode(current["result"]) != encode(old["result"]):
                        evidence(db, "result_conflict", {"call_id": call_id, "snapshot": snapshot})
                    current.update(result_status="available", result=old["result"])
                if current["status"] in ("rejected", "failed", "cancelled"):
                    current.pop("result", None)
                    current["result_status"] = "unavailable"
                    if "error" not in current and "error" in old:
                        current["error"] = old["error"]
                _snapshot(current)
            except (ValueError, TypeError, KeyError) as error:
                evidence(db, "broker_protocol_error", {"call_id": call_id, "reason": str(error)})
                current = old
            if encode(current) != row["state"]:
                db.execute("UPDATE calls SET state=? WHERE call_id=?", (encode(current), call_id))
                payload = {"type": "call_status", "snapshot": current}
                # An unchanged observation emits nothing. Returning to a previously
                # observed state is a NEW transition (e.g. uncertainty clears again).
                offset = self._session(db, connection_id)["next_offset"]
                self._emit(db, connection_id, call_id + ":observation:" + str(offset), payload=payload)
                if current["status"] == "succeeded" and current["result_status"] == "available":
                    payload = {"type": "call_result", "call_id": call_id, "result": current["result"]}
                    self._emit(db, connection_id, call_id + ":result", payload=payload)
            return current

    def _broker_observe(self, connection_id, call_id, method):
        with self.store.database() as db:
            row = self._call(db, connection_id, call_id)
            if row["intent"] is None:
                return _ok(decode(row["state"]))
            intent, state = decode(row["intent"]), decode(row["state"])
        try:
            snapshot = _copy(getattr(self.broker, method)(intent))
        except Exception as error:
            state.update(uncertainty=True, uncertain_about=list(dict.fromkeys([*state["uncertain_about"], "execution"])))
            current = self._observe(connection_id, call_id, state)
            result = error_result("unconfirmed", "broker_unconfirmed", "Original batch execution still requires reconciliation.")
            result["value"] = current
            with self.store.database(write=True) as db:
                evidence(db, "broker_unconfirmed", {"call_id": call_id, "exception": type(error).__name__})
            return result
        return _ok(self._observe(connection_id, call_id, snapshot))

    def _inspect_call(self, request, intent, recovering):
        params = request["params"]
        with self.store.call_lock(params["call_id"]):
            return self._broker_observe(params["connection_id"], params["call_id"], "inspect")

    def _poll(self, request, intent, recovering):
        params = request["params"]
        with self.store.database() as db:
            session = self._session(db, params["connection_id"])
            page, _ = self._poll_page(db, session, params, through=session["next_offset"] - 1)
            return _ok(page)

    def _poll_page(self, db, session, params, *, through):
        if params["limit"] > 1000:
            raise ValueError("Batch poll limit exceeds 1000 messages.")
        connection = session["connection_id"]
        after = 0 if params["after"] is None else self._offset(session, params["after"])
        if after > through:
            raise ValueError("Poll cursor is past the required outbox boundary.")
        rows = db.execute("""SELECT * FROM outbox WHERE connection_id=? AND offset>? AND offset<=?
                          ORDER BY offset LIMIT ?""", (self._outbox_connection(db, connection), after, through, params["limit"])).fetchall()
        offset = rows[-1]["offset"] if rows else after
        receipt = db.execute("SELECT boundary FROM receipts WHERE connection_id=? ORDER BY generation DESC LIMIT 1", (connection,)).fetchone()
        boundary = decode(session["session"])["boundary"] if receipt is None else decode(receipt[0])
        return {"messages": [decode(row["envelope"]) for row in rows], "cursor": self._cursor(connection, offset),
                "gap": False, "boundary": boundary}, offset

    def _cancel(self, connection_id, call_id, cancel_id):
        with self.store.call_lock(call_id):
            with self.store.database(write=True) as db:
                row = self._call(db, connection_id, call_id)
                cancellation = db.execute("SELECT * FROM cancellations WHERE cancel_id=?", (cancel_id,)).fetchone()
                if cancellation is not None:
                    if cancellation["call_id"] != call_id:
                        raise BatchConflict("Cancellation identity belongs to another call.")
                    if cancellation["result"] is not None:
                        return _ok(decode(cancellation["result"]))
                else:
                    db.execute("INSERT INTO cancellations VALUES(?,?,NULL)", (cancel_id, call_id))
                if row["intent"] is None:
                    result = {"accepted": False, "snapshot": decode(row["state"])}
                    db.execute("UPDATE cancellations SET result=? WHERE cancel_id=?", (encode(result), cancel_id))
                    return _ok(result)
                native = decode(row["intent"])
            try:
                result = _copy(self.broker.cancel(native, cancel_id))
                _shape(result, ("accepted", "snapshot"), label="broker cancellation")
                if type(result["accepted"]) is not bool:
                    raise ValueError("Cancellation accepted must be boolean.")
                result["snapshot"] = self._observe(connection_id, call_id, result["snapshot"])
            except Exception:
                return error_result("unconfirmed", "cancel_unconfirmed", "Original cancellation requires reconciliation.")
            with self.store.database(write=True) as db:
                db.execute("UPDATE cancellations SET result=? WHERE cancel_id=?", (encode(result), cancel_id))
            return _ok(result)

    def _cancel_call(self, request, intent, recovering):
        params = request["params"]
        return self._cancel(params["connection_id"], params["call_id"], params["cancel_id"])

    def _close(self, request, intent, recovering):
        params = request["params"]
        with self.store.database(write=True) as db:
            session = self._session(db, params["connection_id"])
            db.execute("UPDATE sessions SET disconnected=1,terminating=MAX(terminating,?) WHERE connection_id=?",
                       (int(params["action"] == "terminate"), params["connection_id"]))
            if params["action"] == "disconnect":
                return _ok({"disconnected": True, "terminated": bool(session["terminated"])})
            calls = [row[0] for row in db.execute("SELECT call_id FROM calls WHERE connection_id=? ORDER BY call_id", (params["connection_id"],))]
        for call_id in calls:
            self._cancel(params["connection_id"], call_id, "terminate:" + session["system_id"] + ":" + call_id)
            with self.store.call_lock(call_id):
                self._broker_observe(params["connection_id"], call_id, "inspect")
        with self.store.database(write=True) as db:
            states = [decode(row[0]) for row in db.execute("SELECT state FROM calls WHERE connection_id=?", (params["connection_id"],))]
            if any(state["status"] not in _TERMINAL or state["uncertainty"] for state in states):
                result = error_result("unconfirmed", "termination_unconfirmed", "Original batch executions are not all confirmed stopped.")
                result["value"] = {"disconnected": True, "terminated": False}
                return result
            db.execute("UPDATE sessions SET terminated=1 WHERE connection_id=?", (params["connection_id"],))
            return _ok({"disconnected": True, "terminated": True})


__all__ = ["BatchAdapter", "BatchConflict"]
