"""Durable externally driven callback simulations through the Adapter contract.

The model is trusted code with JSON state, not a native-effect broker. Its hooks
may mutate their detached state and emit callbacks but must not perform external
I/O/effects. State, requests, call observations and emitted envelopes commit
atomically. Real hardware/external workers require a separate native journal.
Only protocol/control/outbox helpers are reused from the bounded batch provider.
"""

from __future__ import annotations

import math
import re
import time
from uuid import uuid4

from .._adapter_transport_contracts import validate_params
from .._callback_receipts import (ACKNOWLEDGE_V2_MAX_BYTES, ACKNOWLEDGE_V2_MAX_MESSAGES,
                                  initial_prefix_digest, next_prefix_digest)
from .._content_identity import request_digest
from .._evaluation_records import _boundary, _require_value, _shape, _snapshot, validate_message_envelope
from ._callback_store import CallbackConflict, Store
from ._batch_store import BatchConflict, decode, encode
from .batch_adapter import BatchAdapter, _copy, _ok, _TERMINAL
from .journal import RequestJournal
from .protocol import Dispatcher, Method, _text, _validator, encode_json, error_result


_RECEIPT_SCOPE = ("receipt_id", "provider_id", "system_id", "connection_id", "cursor", "boundary")
_MESSAGE_IDENTITY = ("message_id", "sender_id", "sequence", "position")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _emission(*parts):
    """Unambiguous provider-private emission identity for arbitrary wire IDs."""
    return encode(["callback-v1", *parts])


class CallbackAdapter(BatchAdapter):
    """An external-clock, null-control provider for a fixed pure simulation model.

    initialize(initial, emit) -> JSON state
    submit(state, call_body, request_data_or_none, emit) -> CallSnapshot
    advance(state, until, emit) -> list[CallSnapshot]
    advance_exact(state, system_time, emit) -> list[CallSnapshot] (optional)
    cancel(state, call_id, emit) -> CallSnapshot
    system_time(state) -> finite simulation clock

    emit receives operation_requested, request_closed or event MessageBody.
    The model's code is part of the fixed declared Environment ProgramRef.
    Coordinator acknowledgements use a separate trusted private exchange.
    """

    def __init__(self, state_dir, *, deployment, coordinator_id, interface, initialization_schema, config, model):
        if not isinstance(deployment, dict) or not isinstance(coordinator_id, str) or not coordinator_id:
            raise ValueError("A fixed deployment and coordinator identity are required.")
        self.coordinator_id, self.model = coordinator_id, model
        if (not isinstance(interface, dict) or set(interface) - {"operations", "events", "description"}
                or not isinstance(interface.get("operations"), dict) or not isinstance(interface.get("events"), dict)
                or not (interface["operations"] or interface["events"])):
            raise ValueError("Callback EnvironmentInterface requires operations and events maps "
                             "with at least one declared operation or event.")
        self.interface, self.config = _copy(interface), _copy(config)
        self.initials = _validator(initialization_schema)
        for operation in interface["operations"].values():
            _validator(operation["arguments_schema"])
            _validator(operation["result_schema"])
        binding = {"format": "optpilot.callback-adapter.v1", "deployment": deployment, "coordinator_id": coordinator_id,
                   "interface": interface, "initialization_schema": initialization_schema, "config": config}
        self.store = Store(state_dir, binding)
        self.provider_id = self.store.identity
        self._ack_binding_digest = request_digest({"provider_id": self.provider_id, "deployment": deployment})
        self.journal = RequestJournal(self.store.directory / "requests.sqlite3", provider_id=self.provider_id, binding=binding)
        self.store.initialized()
        self.methods = {"describe": Method.read(revision="callback-v1", params_schema={"type": "null"},
            value_schema={"type": "object"}, read=lambda request: _ok(self.describe()))}
        fields = {
            "open": ("mode", "config", "initial", "events"), "poll": ("connection_id", "after", "limit"),
            "set_access": ("connection_id", "assignment_id", "expected_revision", "active", "control"),
            "submit_call": ("connection_id", "assignment_id", "revision", "message"),
            "inspect_call": ("connection_id", "call_id"), "cancel_call": ("connection_id", "call_id", "cancel_id"),
            "advance": ("connection_id", "until"), "close": ("connection_id", "action"),
        }
        for name, required in fields.items():
            schema = {"type": "object", "required": list(required), "additionalProperties": False,
                      "properties": {key: {} for key in required}}
            if name == "poll":
                method = Method.read(revision="callback-v1", params_schema=schema, value_schema={"type": "object"},
                                     read=lambda request: self._handle(request, None, False))
            else:
                method = Method.action(revision="callback-v1", params_schema=schema, value_schema={"type": "object"},
                    prepare=self._prepare, execute=lambda request, intent: self._handle(request, intent, False),
                    reconcile=lambda request, intent: self._handle(request, intent, True))
            self.methods[name] = method
        self.dispatcher = Dispatcher(self.journal, self.methods)

    def _prepare(self, request):
        validate_params(request["method"], request["params"])
        intent = _copy(request)
        if request["method"] == "open":
            intent.update(system_id="callback-system-" + uuid4().hex, connection_id="callback-connection-" + uuid4().hex,
                          sender_id="callback-sender-" + uuid4().hex)
        return intent

    def _cursor(self, connection_id, offset):
        return "callback:" + self.provider_id + ":" + connection_id + ":" + str(offset)

    def _acknowledgement_origin(self, session):
        return initial_prefix_digest(binding_digest=self._ack_binding_digest, coordinator_id=self.coordinator_id,
                                     system_id=session["system_id"], connection_id=session["connection_id"])

    def _acknowledgement_offset(self, session, receipt):
        if receipt["provider_id"] != self.provider_id or receipt["system_id"] != session["system_id"]:
            raise BatchConflict("Coordinator receipt targets another provider/system.")
        return self._offset(session, receipt["cursor"])

    def _verified_outbox_digest(self, db, session, *, boundary, start, stop, messages, base, legacy=False):
        """Verify and bind the original outbox positions under the caller's write lock."""
        if not isinstance(messages, list) or len(messages) != stop - start:
            raise ValueError("Receipt must cover its exact contiguous outbox range.")
        connection = self._outbox_connection(db, session["connection_id"])
        rows = db.execute("""SELECT offset,message_id,sender_id,sequence,envelope,record_position FROM outbox
            WHERE connection_id=? AND offset>? AND offset<=? ORDER BY offset""", (connection, start, stop))
        for offset, (row, item) in enumerate(zip(rows, messages, strict=True), start + 1):
            _shape(item, _MESSAGE_IDENTITY if legacy else (*_MESSAGE_IDENTITY, "envelope_digest"),
                   label="Callback receipt message")
            if row["offset"] != offset or type(item["sequence"]) is not int or any(
                    item[key] != row[key] for key in ("message_id", "sender_id", "sequence")):
                raise BatchConflict("Receipt message identity differs from the retained envelope.")
            position = item["position"]
            if type(position) is not int or not 1 <= position <= min(boundary["position"], 2**63 - 1):
                raise ValueError("Receipt position must be within its confirmed boundary and ledger range.")
            envelope_digest = request_digest(decode(row["envelope"]))
            if not legacy and item["envelope_digest"] != envelope_digest:
                raise BatchConflict("Receipt envelope digest differs from the retained envelope.")
            saved_position = row["record_position"]
            if saved_position is not None or legacy:
                if saved_position != position:
                    raise BatchConflict("A message's original Core record position cannot change.")
            else:
                if db.execute("SELECT 1 FROM outbox WHERE connection_id=? AND record_position=?",
                              (connection, position)).fetchone():
                    raise BatchConflict("Distinct messages cannot share one Core record position.")
                db.execute("UPDATE outbox SET record_position=? WHERE connection_id=? AND offset=?",
                           (position, connection, offset))
            base = next_prefix_digest(base, offset, {**item, "envelope_digest": envelope_digest})
        return base

    def _latest_acknowledgement(self, db, session):
        latest = db.execute("""SELECT generation,receipt_id,offset,boundary,request_digest,prefix_digest
            FROM receipts WHERE connection_id=? ORDER BY generation DESC LIMIT 1""",
            (session["connection_id"],)).fetchone()
        if latest is None:
            return None
        result = dict(latest)
        if result["prefix_digest"] is None:
            # Old provider versions retained the exact full receipt. Validate it
            # against the retained outbox before accepting it as a new base.
            raw = db.execute("SELECT value FROM receipts WHERE generation=?", (latest["generation"],)).fetchone()[0]
            old = decode(raw)
            _shape(old, (*_RECEIPT_SCOPE, "messages"), label="legacy Callback receipt")
            _boundary(old["boundary"])
            if (old["receipt_id"] != latest["receipt_id"] or old["connection_id"] != session["connection_id"]
                    or encode(old["boundary"]) != latest["boundary"] or old["boundary"]["system_time"] is not None
                    or self._acknowledgement_offset(session, old) != latest["offset"]):
                raise BatchConflict("Legacy Callback receipt differs from its stored provider cut.")
            result["prefix_digest"] = self._verified_outbox_digest(db, session, boundary=old["boundary"],
                start=0, stop=latest["offset"], messages=old["messages"],
                base=self._acknowledgement_origin(session), legacy=True)
            result["request_digest"] = request_digest(old)
            db.execute("UPDATE receipts SET request_digest=?,prefix_digest=? WHERE generation=?",
                       (result["request_digest"], result["prefix_digest"], latest["generation"]))
        return result

    @staticmethod
    def _acknowledgement_reply(row):
        return {"receipt_id": row["receipt_id"], "generation": row["generation"], "end_offset": row["offset"],
                "prefix_digest": row["prefix_digest"], "request_digest": row["request_digest"]}

    def acknowledgement_status(self, connection_id):
        """Report the latest durable private reply, including a verified legacy receipt."""
        with self.store.database(write=True) as db:
            latest = self._latest_acknowledgement(db, self._session(db, connection_id))
            return None if latest is None else self._acknowledgement_reply(latest)

    def acknowledge_v2(self, receipt):
        """Bind exactly the next verified outbox range to an original Core poll."""
        _shape(receipt, (*_RECEIPT_SCOPE, "binding_digest", "start_offset", "end_offset",
                         "base_digest", "prefix_digest", "messages"), label="compact Callback receipt")
        _text(receipt["receipt_id"], "receipt_id")
        for key in ("binding_digest", "base_digest", "prefix_digest"):
            if not isinstance(receipt[key], str) or not _SHA256.fullmatch(receipt[key]):
                raise ValueError(f"{key} must be a SHA-256 digest.")
        for key in ("start_offset", "end_offset"):
            if type(receipt[key]) is not int or receipt[key] < 0:
                raise ValueError(f"{key} must be a nonnegative offset.")
        messages = receipt["messages"]
        if not isinstance(messages, list) or len(messages) > ACKNOWLEDGE_V2_MAX_MESSAGES:
            raise ValueError("Compact Callback receipt exceeds its message limit.")
        encode_json(receipt, max_bytes=ACKNOWLEDGE_V2_MAX_BYTES)
        boundary = receipt["boundary"]
        _boundary(boundary)
        if boundary["system_time"] is not None or boundary["wall_time"] > time.time():
            raise ValueError("A Callback receipt requires a committed wall clock and system_time:null.")
        if receipt["binding_digest"] != self._ack_binding_digest:
            raise BatchConflict("Coordinator receipt targets another Callback deployment.")
        digest = request_digest(receipt)
        with self.store.database(write=True) as db:
            old = db.execute("""SELECT generation,receipt_id,offset,request_digest,prefix_digest,value=''
                AS compact FROM receipts WHERE receipt_id=?""", (receipt["receipt_id"],)).fetchone()
            if old is not None:
                if not old["compact"] or old["request_digest"] != digest:
                    raise BatchConflict("Coordinator receipt identity is already fixed.")
                return self._acknowledgement_reply(old)
            session = self._session(db, receipt["connection_id"])
            stop = self._acknowledgement_offset(session, receipt)
            if stop != receipt["end_offset"]:
                raise ValueError("Compact Callback receipt end differs from its cursor.")
            previous = self._latest_acknowledgement(db, session)
            start = previous["offset"] if previous is not None else 0
            base = previous["prefix_digest"] if previous is not None else self._acknowledgement_origin(session)
            if (receipt["start_offset"], receipt["base_digest"]) != (start, base) or stop < start:
                raise BatchConflict("Compact Callback receipt differs from the verified prior cut.")
            prior_boundary = decode(previous["boundary"] if previous is not None else session["session"])
            if previous is None:
                prior_boundary = prior_boundary["boundary"]
            if any(boundary[key] < prior_boundary[key] for key in ("position", "wall_time")):
                raise ValueError("A new coordinator receipt cannot rewind the confirmed boundary.")
            prefix = self._verified_outbox_digest(db, session, boundary=boundary, start=start, stop=stop,
                                                   messages=messages, base=base)
            if prefix != receipt["prefix_digest"]:
                raise BatchConflict("Compact Callback receipt prefix digest differs from the retained outbox.")
            generation = db.execute("""INSERT INTO receipts
                (receipt_id,connection_id,offset,boundary,value,request_digest,prefix_digest)
                VALUES(?,?,?,?,'',?,?)""", (receipt["receipt_id"], session["connection_id"], stop,
                encode(boundary), digest, prefix)).lastrowid
            return self._acknowledgement_reply({"receipt_id": receipt["receipt_id"], "generation": generation,
                "offset": stop, "request_digest": digest, "prefix_digest": prefix})

    def describe(self):
        description = super().describe()
        description["open_modes"] = ["create", "connect"]
        description["configuration_schema"] = {"anyOf": [description["configuration_schema"], {
            "type": "object", "required": ["system_id"], "additionalProperties": False,
            "properties": {"system_id": {"type": "string", "minLength": 1}},
        }]}
        if callable(getattr(self.model, "advance_exact", None)):
            description["extensions"]["exact_system_clock"] = {
                "arguments_schema": {"type": "number"}, "result_schema": {"type": "number"},
                "description": "Advance can commit an exact system time and collection prefix.",
            }
        return description

    def _model_connection(self, db, connection_id):
        link = db.execute("SELECT model_connection_id FROM connected_sessions WHERE connection_id=?", (connection_id,)).fetchone()
        return connection_id if link is None else link["model_connection_id"]

    def _outbox_end(self, session):
        cut = session["disconnect_offset"]
        return super()._outbox_end(session) if cut is None else cut

    def _clock(self, state):
        value = self.model.system_time(state)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("The model must report a finite simulation clock.")
        return value

    def _model(self, db, connection):
        row = db.execute("SELECT * FROM models WHERE connection_id=?", (self._model_connection(db, connection),)).fetchone()
        if row is None:
            raise ValueError("Unknown native simulation state.")
        return decode(row["state"])

    def _save_model(self, db, connection, state):
        self._clock(state)
        db.execute("UPDATE models SET state=? WHERE connection_id=?", (encode(state), self._model_connection(db, connection)))

    def _emit(self, db, connection_id, key, *, payload=None, envelope=None):
        old = db.execute("SELECT envelope FROM outbox WHERE connection_id=? AND emission_key=?", (connection_id, key)).fetchone()
        if old is not None:
            saved = decode(old[0])
            if ((envelope is not None and encode(saved) != encode(envelope))
                    or (payload is not None and encode(saved["payload"]) != encode(payload))):
                raise CallbackConflict("Emission identity differs from its original message.")
            return saved
        return super()._emit(db, connection_id, key, payload=payload, envelope=envelope)

    def source_metadata(self, connection_id, message_ids):
        """Return retained native associations through the trusted host only."""
        if (not isinstance(message_ids, list) or any(not isinstance(value, str) or not value for value in message_ids)
                or len(set(message_ids)) != len(message_ids)):
            raise ValueError("Source metadata requires distinct message identities.")
        with self.store.database() as db:
            session = self._session(db, connection_id)
            messages = []
            for identity in message_ids:
                envelope = db.execute("SELECT envelope FROM outbox WHERE connection_id=? AND message_id=?",
                                      (connection_id, identity)).fetchone()
                if envelope is None:
                    raise ValueError("Source metadata cannot read another connection's messages.")
                source = db.execute("""SELECT n.*,n.rowid AS source_rowid FROM native_callbacks n JOIN callback_sources s USING(source_id)
                                       WHERE s.message_id=?""", (identity,)).fetchone()
                if source is None:
                    retained = None
                else:
                    payload = decode(source["body"])
                    retained = {"source_id": source["source_id"], "model_connection_id": source["model_connection_id"],
                                "system_time": source["system_time"], "payload": payload}
                    if payload.get("type") == "event":
                        declaration = self.interface["events"].get(payload.get("event"), {})
                        references = declaration.get("source_references", [])
                        if references:
                            retained["resolved_references"] = self._resolved_references(
                                db, connection_id, source, payload, references)
                messages.append({"message_id": identity, "source": retained})
            return {"provider_id": self.provider_id, "connection_id": connection_id,
                    "system_id": session["system_id"], "messages": messages}

    def _reference_ids(self, body, reference):
        data = body.get("data")
        values = data.get(reference["source_ids_field"]) if isinstance(data, dict) else None
        if isinstance(data, dict) and reference["message_ids_field"] in data:
            raise ValueError("Native callback cannot supply the resolved message ID field.")
        if (not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values)
                or len(set(values)) != len(values)):
            raise ValueError(f"Native event {body.get('event')!r} must provide distinct string IDs in "
                             f"{reference['source_ids_field']!r}.")
        return values

    def _resolved_references(self, db, connection_id, source, body, references):
        resolved = []
        for reference in references:
            source_ids = self._reference_ids(body, reference)
            message_ids = []
            for identity in source_ids:
                matches = db.execute("""SELECT n.source_id
                    FROM native_callbacks n
                    JOIN json_each(n.body, '$.data') field
                    WHERE n.model_connection_id=? AND n.rowid<?
                    AND json_extract(n.body,'$.type')='event' AND json_extract(n.body,'$.event')=?
                    AND field.key=? AND field.type='text' AND field.value=? LIMIT 2""",
                    (source["model_connection_id"], source["source_rowid"],
                     reference["source_event"], reference["identity_field"], identity)).fetchall()
                if len(matches) != 1:
                    raise ValueError(f"Source ID {identity!r} must identify exactly one earlier "
                                     f"{reference['source_event']!r} event.")
                translated = db.execute("""SELECT o.message_id FROM outbox o
                    JOIN callback_sources s USING(message_id)
                    WHERE o.connection_id=? AND s.source_id=? LIMIT 2""",
                    (connection_id, matches[0]["source_id"])).fetchall()
                if len(translated) != 1:
                    raise ValueError(f"Source event {reference['source_event']!r} has no unique message "
                                     "for this callback connection.")
                message_ids.append(translated[0]["message_id"])
            resolved.append({**reference, "source_ids": source_ids, "message_ids": message_ids})
        return resolved

    def _translated_event_body(self, db, connection_id, source, body):
        declaration = self.interface["events"][body["event"]]
        references = declaration.get("source_references", [])
        if not references:
            return body
        mapping = self._resolved_references(db, connection_id, source, body, references)
        translated = _copy(body)
        for reference, resolved in zip(references, mapping):
            translated["data"].pop(reference["source_ids_field"])
            translated["data"][reference["message_ids_field"]] = resolved["message_ids"]
        _require_value(translated["data"], declaration["schema"], "event.data")
        return translated

    def _translate_callback(self, db, connection, source):
        session = self._session(db, connection)
        if source["target_connection_id"] not in (None, connection):
            return
        body = decode(source["body"])
        key = _emission("source", source["source_id"])
        if db.execute("SELECT 1 FROM outbox WHERE connection_id=? AND emission_key=?", (connection, key)).fetchone():
            return
        if body["type"] in ("operation_requested", "request_closed"):
            native_id = body["request_id"]
            alias = db.execute("""SELECT request_id FROM request_aliases
                WHERE connection_id=? AND model_connection_id=? AND native_request_id=?""",
                (connection, source["model_connection_id"], native_id)).fetchone()
            if alias is None:
                if body["type"] != "operation_requested":
                    raise CallbackConflict("Request closure has no original stream alias.")
                alias_id = native_id if connection == source["model_connection_id"] else "callback-request-" + uuid4().hex
                while db.execute("""SELECT 1 FROM request_aliases a JOIN sessions s USING(connection_id)
                                    WHERE s.system_id=? AND a.request_id=?""", (session["system_id"], alias_id)).fetchone():
                    alias_id = "callback-request-" + uuid4().hex
                db.execute("INSERT INTO request_aliases VALUES(?,?,?,?)",
                           (connection, alias_id, source["model_connection_id"], native_id))
            else:
                alias_id = alias["request_id"]
            body["request_id"] = alias_id
        elif body["type"] == "event":
            body = self._translated_event_body(db, connection, source, body)
        envelope = {"message_id": "callback-message-" + uuid4().hex, "sender_id": session["sender_id"],
                    "system_id": session["system_id"], "sequence": session["next_sequence"],
                    "system_time": source["system_time"], "payload": body}
        self._emit(db, connection, key, envelope=envelope)
        db.execute("UPDATE sessions SET next_sequence=next_sequence+1 WHERE connection_id=?", (connection,))
        db.execute("INSERT INTO callback_sources VALUES(?,?)", (envelope["message_id"], source["source_id"]))

    def _callbacks(self, db, connection, cause, messages, state):
        origin = connection
        connection = self._model_connection(db, connection)
        session = self._session(db, connection)
        subscriptions = decode(db.execute("SELECT events FROM models WHERE connection_id=?", (connection,)).fetchone()[0])
        for index, entry in enumerate(messages):
            clock, body = entry if isinstance(entry, tuple) else (None, entry)
            kind = body.get("type")
            if kind == "operation_requested":
                operation = self.interface["operations"].get(body.get("operation"))
                if operation is None or operation["call_mode"] not in ("on_request", "both"):
                    raise ValueError("Model requested an unsupported operation.")
                _require_value(body["data"], operation.get("request_data_schema", {"type": "null"}), "request.data")
                if db.execute("SELECT 1 FROM native_requests WHERE connection_id=? AND request_id=?", (connection, body["request_id"])).fetchone():
                    raise CallbackConflict("Native request identity cannot be reused.")
                db.execute("INSERT INTO native_requests VALUES(?,?,?,?,'open',NULL)",
                           (connection, body["request_id"], body["operation"], encode(body["data"])))
            elif kind == "request_closed":
                row = db.execute("SELECT * FROM native_requests WHERE connection_id=? AND request_id=?", (connection, body["request_id"])).fetchone()
                if row is None or row["state"] != "open":
                    raise CallbackConflict("Native request closure must target its original open request.")
                db.execute("UPDATE native_requests SET state='closed',reason=? WHERE connection_id=? AND request_id=?",
                           (body["reason"], connection, body["request_id"]))
            elif kind == "event":
                declaration = self.interface["events"].get(body.get("event"))
                if declaration is None:
                    raise ValueError("Undeclared model event.")
                references = declaration.get("source_references", [])
                if references:
                    for reference in references:
                        self._reference_ids(body, reference)
                else:
                    _require_value(body["data"], declaration["schema"], "event.data")
                if body["event"] not in subscriptions:
                    continue
            else:
                raise ValueError("A simulation callback must request, close a request or emit an event.")
            target = None
            if kind == "event" and "call_id" in body:
                call = db.execute("SELECT connection_id FROM calls WHERE call_id=?", (body["call_id"],)).fetchone()
                target = origin if call is None else call["connection_id"]
            source_id = "callback-source-" + uuid4().hex
            db.execute("INSERT INTO native_callbacks VALUES(?,?,?,?,?,?)",
                       (source_id, connection, _emission("callback", cause, index), encode(body), clock, target))
            source = db.execute("SELECT *,rowid AS source_rowid FROM native_callbacks WHERE source_id=?",
                                (source_id,)).fetchone()
            for recipient in db.execute("SELECT connection_id FROM sessions WHERE system_id=? AND disconnect_offset IS NULL",
                                        (session["system_id"],)).fetchall():
                self._translate_callback(db, recipient["connection_id"], source)

    def _open(self, request, intent, recovering):
        params = request["params"]
        if len(set(params["events"])) != len(params["events"]) or set(params["events"]) - self.interface["events"].keys():
            raise ValueError("Unknown or duplicate event subscription.")
        with self.store.database(write=True) as db:
            old = db.execute("SELECT session FROM sessions WHERE open_request=?", (request["id"],)).fetchone()
            if old:
                return _ok(decode(old[0]))
            if params["mode"] == "connect":
                return self._connect(db, request, intent)
            if encode(params["config"]) != encode(self.config):
                raise BatchConflict("Environment configuration differs from this fixed deployment.")
            self.initials.validate(params["initial"])
            callbacks = []
            state = self.model.initialize(_copy(params["initial"]), callbacks.append)
            session = {"system_id": intent["system_id"], "connection_id": intent["connection_id"],
                "coordinator_id": self.coordinator_id, "clock_mode": "external",
                "boundary": {"position": 0, "wall_time": time.time(), "system_time": self._clock(state)}}
            db.execute("INSERT INTO sessions(connection_id,system_id,open_request,initial,session,sender_id) VALUES(?,?,?,?,?,?)",
                       (session["connection_id"], session["system_id"], request["id"], encode(params["initial"]), encode(session), intent["sender_id"]))
            db.execute("INSERT INTO models VALUES(?,?,?)", (session["connection_id"], encode(state), encode(params["events"])))
            self._callbacks(db, session["connection_id"], ["method", request["id"]], callbacks, state)
            return _ok(session)

    def _connect(self, db, request, intent):
        params = request["params"]
        config = params["config"]
        if type(config) is not dict or set(config) != {"system_id"} or not isinstance(config["system_id"], str) or not config["system_id"]:
            raise ValueError("Connect config must select one existing local system_id.")
        owner = db.execute("""SELECT s.*,m.events FROM sessions s JOIN models m USING(connection_id)
                            WHERE s.system_id=?""", (config["system_id"],)).fetchone()
        if owner is None or owner["terminating"] or owner["terminated"]:
            raise ValueError("The requested local simulation is unavailable.")
        if self._pending_advance(db, owner["system_id"]):
            return error_result("unconfirmed", "advance_pending", "Reconcile the original advance before connecting a new stream.")
        if set(params["events"]) != set(decode(owner["events"])):
            return error_result("unsupported", "subscription_mismatch", "Shared connections require the existing event subscription.")
        position = db.execute("""SELECT coalesce(max((
                SELECT json_extract(r.boundary,'$.position') FROM receipts r WHERE r.connection_id=s.connection_id
                ORDER BY r.generation DESC LIMIT 1)),0)
            FROM sessions s WHERE s.system_id=?""", (owner["system_id"],)).fetchone()[0]
        session = {"system_id": owner["system_id"], "connection_id": intent["connection_id"],
                   "coordinator_id": self.coordinator_id, "clock_mode": "external",
                   "boundary": {"position": position, "wall_time": time.time(), "system_time": None}}
        db.execute("""INSERT INTO sessions(connection_id,system_id,open_request,initial,session,sender_id)
                      VALUES(?,?,?,?,?,?)""", (session["connection_id"], session["system_id"], request["id"],
                                                encode(None), encode(session), intent["sender_id"]))
        db.execute("INSERT INTO connected_sessions VALUES(?,?)", (session["connection_id"], owner["connection_id"]))
        for source in db.execute("""SELECT *,rowid AS source_rowid FROM native_callbacks
            WHERE model_connection_id=? ORDER BY rowid""", (owner["connection_id"],)).fetchall():
            self._translate_callback(db, session["connection_id"], source)
        return _ok(session)

    def _snapshot_for(self, snapshot, call_id, operation):
        _snapshot(snapshot)
        if snapshot["call_id"] != call_id:
            raise ValueError("Model snapshot identifies a different native call.")
        if snapshot["uncertainty"]:
            raise ValueError("Transactional pure simulation state cannot claim unknown native effects.")
        if snapshot["result_status"] == "available":
            _require_value(snapshot["result"], self.interface["operations"][operation]["result_schema"], "call.result")
        return _copy(snapshot)

    def _observe_native(self, db, connection, snapshot, cause):
        session = self._session(db, connection)
        row = db.execute("""SELECT c.* FROM calls c JOIN sessions s USING(connection_id)
                            WHERE c.call_id=? AND s.system_id=?""", (snapshot["call_id"], session["system_id"])).fetchone()
        if row is None:
            raise ValueError("Model observed a call outside this system.")
        old, original = decode(row["state"]), decode(row["original"])
        current = self._snapshot_for(snapshot, row["call_id"], original["message"]["payload"]["operation"])
        if old["status"] in _TERMINAL and old["status"] != current["status"]:
            raise CallbackConflict("A terminal native call status cannot change.")
        if old["result_status"] == "available":
            if current["status"] in ("failed", "rejected", "cancelled"):
                raise CallbackConflict("A native failure cannot discard an acquired successful result.")
            if current["result_status"] == "available" and encode(old["result"]) != encode(current["result"]):
                raise CallbackConflict("A native call's acquired result cannot change.")
            current.update(result_status="available", result=old["result"])
        if encode(old) != encode(current):
            db.execute("UPDATE calls SET state=? WHERE call_id=?", (encode(current), row["call_id"]))
            self._emit(db, row["connection_id"], _emission("status", cause, row["call_id"]), payload={"type": "call_status", "snapshot": current})
            if current["result_status"] == "available":
                self._emit(db, row["connection_id"], _emission("call", row["call_id"], "result"), payload={"type": "call_result", "call_id": row["call_id"], "result": current["result"]})
        return current

    def _submit_call(self, request, intent, recovering):
        params = request["params"]
        envelope = validate_message_envelope(params["message"])
        body, call_id = envelope["payload"], envelope["payload"]["call_id"]
        with self.store.database(write=True) as db:
            session = self._session(db, params["connection_id"])
            old = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
            if old is not None:
                if old["original"] != encode(params):
                    raise BatchConflict("Call identity is bound to its original envelope and authority.")
                return _ok(decode(old["state"]))
            if session["disconnected"] or session["terminating"]:
                raise ValueError("Closed or terminating connections cannot submit new calls.")
            if envelope["system_id"] != session["system_id"] or envelope["sender_id"] == session["sender_id"]:
                raise ValueError("Call must retain this system's distinct Core sender.")
            control = db.execute("SELECT * FROM controls WHERE assignment_id=?", (params["assignment_id"],)).fetchone()
            error, raw_request = None, None
            operation = self.interface["operations"].get(body["operation"])
            if (control is None or not control["active"]
                or control["connection_id"] != params["connection_id"] or control["revision"] != params["revision"] or control["pending_request"] is not None):
                error = ("reply_permission_revoked", "Current confirmed control does not authorize this new call.")
            elif operation is None:
                error = ("forbidden", "Unknown operation.")
            elif "request_id" in body:
                raw_request = db.execute("""SELECT n.* FROM native_requests n JOIN request_aliases a
                    ON n.connection_id=a.model_connection_id AND n.request_id=a.native_request_id
                    WHERE a.connection_id=? AND a.request_id=?""", (params["connection_id"], body["request_id"])).fetchone()
                if raw_request is None or raw_request["state"] != "open":
                    error = ("request_closed", "Original request is absent or closed.")
                elif raw_request["operation"] != body["operation"] or operation["call_mode"] not in ("on_request", "both"):
                    error = ("forbidden", "Request operation differs from the submitted operation.")
            elif operation["call_mode"] not in ("proactive", "both"):
                error = ("forbidden", "This operation requires its original request.")
            state = self._model(db, params["connection_id"])
            callbacks = []
            if error is None:
                try:
                    _require_value(body["arguments"], operation["arguments_schema"], "arguments")
                    proposed = _copy(state)
                    native_body = _copy(body)
                    if raw_request is not None:
                        native_body["request_id"] = raw_request["request_id"]
                    snapshot = self._snapshot_for(self.model.submit(proposed, native_body,
                        None if raw_request is None else {"data": decode(raw_request["data"])},
                        lambda body: callbacks.append((self._clock(proposed), _copy(body)))), call_id, body["operation"])
                    if callable(getattr(self.model, "advance_exact", None)) and self._clock(proposed) != self._clock(state):
                        raise ValueError("Exact-clock models may change system time only through advance.")
                except ValueError as problem:
                    error = ("invalid_arguments", str(problem))
            if error is not None:
                snapshot = self._rejected(call_id, *error)
            elif snapshot["status"] != "rejected":
                state = proposed
                if raw_request is not None:
                    callbacks.append((self._clock(state), {"type": "request_closed", "request_id": raw_request["request_id"], "reason": "answered"}))
                self._save_model(db, params["connection_id"], state)
                self._callbacks(db, params["connection_id"], ["method", request["id"]], callbacks, state)
            native = None if snapshot["status"] == "rejected" else {"submission_id": "callback:" + self.provider_id + ":" + call_id}
            db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (call_id, params["connection_id"], encode(params), None if native is None else encode(native), encode(snapshot)))
            self._emit(db, params["connection_id"], _emission("call", call_id, "submission"), envelope=envelope)
            self._emit(db, params["connection_id"], _emission("call", call_id, "admission"), payload={"type": "call_status", "snapshot": snapshot})
            if snapshot["result_status"] == "available":
                self._emit(db, params["connection_id"], _emission("call", call_id, "result"), payload={"type": "call_result", "call_id": call_id, "result": snapshot["result"]})
            return _ok(snapshot)

    def _inspect_call(self, request, intent, recovering):
        with self.store.database() as db:
            params = request["params"]
            return _ok(decode(self._call(db, params["connection_id"], params["call_id"])["state"]))

    def _poll(self, request, intent, recovering):
        params = request["params"]
        connection = params["connection_id"]
        with self.store.database() as db:
            session = self._session(db, connection)
            pending = None if session["disconnected"] else self._pending_advance(db, session["system_id"])
            # Page through the pending advance's own outbox prefix first. Later
            # effects stay in the outbox until that prefix is acknowledged.
            prefix = None if pending is None else db.execute(
                "SELECT required_offset FROM advance_prefixes WHERE request_id=? AND connection_id=?",
                (pending["request_id"], connection)).fetchone()
            through = self._outbox_end(session) if prefix is None else prefix["required_offset"]
            page, offset = self._poll_page(db, session, params, through=through)
            if session["disconnected"] or offset < through:
                clock = None
            else:
                clock = self._clock(self._model(db, connection)) if pending is None else pending["system_time"]
            page["boundary"].update(wall_time=time.time(), system_time=clock)
            return _ok(page)

    def _pending_advance(self, db, system_id):
        return db.execute("""SELECT a.* FROM advances a JOIN sessions s USING(connection_id)
                             WHERE s.system_id=? AND a.result IS NULL""", (system_id,)).fetchone()

    def _advance(self, request, intent, recovering):
        params = request["params"]
        with self.store.database(write=True) as db:
            session = self._session(db, params["connection_id"])
            step = db.execute("SELECT * FROM advances WHERE request_id=?", (request["id"],)).fetchone()
            if step is None:
                if session["disconnected"] or session["terminating"]:
                    raise ValueError("Closed simulation cannot advance.")
                if self._pending_advance(db, session["system_id"]):
                    return error_result("unconfirmed", "advance_pending", "Reconcile the original pending advance first.")
                state = self._model(db, params["connection_id"])
                previous = self._clock(state)
                callbacks = []
                def emit(body):
                    callbacks.append((self._clock(state), _copy(body)))

                until = params["until"]
                if "to_system_time" in until:
                    exact = getattr(self.model, "advance_exact", None)
                    if not callable(exact) or self._model_connection(db, params["connection_id"]) != params["connection_id"]:
                        return error_result("unsupported", "exact_system_clock", "This Callback connection lacks exact system-clock advance.")
                    if previous != until["from_system_time"]:
                        raise ValueError("Exact advance's starting system time differs from the native model clock.")
                    target = until["to_system_time"]
                    snapshots = exact(state, target, emit)
                    reached = self._clock(state)
                    observed = [clock for clock, _ in callbacks]
                    if (not previous <= reached <= target
                            or any(not previous <= clock <= reached for clock in observed)
                            or observed != sorted(observed)):
                        raise ValueError("Model passed the exact advance limit or emitted callbacks outside its clock prefix.")
                    if reached == previous and not any(body.get("type") == "operation_requested" for _, body in callbacks):
                        raise ValueError("An exact advance must move the clock or deliver a new operation request.")
                else:
                    snapshots = self.model.advance(state, _copy(until), emit)
                if self._clock(state) < previous:
                    raise ValueError("Simulation time cannot rewind.")
                self._save_model(db, params["connection_id"], state)
                self._callbacks(db, params["connection_id"], ["method", request["id"]], callbacks, state)
                for snapshot in snapshots:
                    self._observe_native(db, params["connection_id"], snapshot, ["method", request["id"]])
                generation = db.execute("SELECT COALESCE(MAX(generation),0) FROM receipts").fetchone()[0]
                offset = self._session(db, params["connection_id"])["next_offset"] - 1
                db.execute("INSERT INTO advances VALUES(?,?,?,?,?,?,?,NULL)",
                           (request["id"], params["connection_id"], encode(params), offset, generation, time.time(), self._clock(state)))
                db.execute("""INSERT INTO advance_prefixes SELECT ?,connection_id,next_offset-1 FROM sessions
                              WHERE system_id=? AND disconnect_offset IS NULL""", (request["id"], session["system_id"]))
                step = db.execute("SELECT * FROM advances WHERE request_id=?", (request["id"],)).fetchone()
            if step["params"] != encode(params):
                raise BatchConflict("Advance identity changed its original parameters.")
            if step["result"] is not None:
                return _ok(decode(step["result"]))
            receipts = db.execute("SELECT boundary FROM receipts WHERE connection_id=? AND generation>? AND offset=? ORDER BY generation",
                                  (params["connection_id"], step["after_generation"], step["required_offset"]))
            receipt = next((row for row in receipts if decode(row["boundary"])["wall_time"] >= step["transition_at"]), None)
            if receipt is None:
                return error_result("unconfirmed", "advance_boundary_pending", "Simulation advanced; its committed Core prefix receipt is required.")
            boundary = {**decode(receipt["boundary"]), "system_time": step["system_time"]}
            db.execute("UPDATE advances SET result=? WHERE request_id=?", (encode(boundary), request["id"]))
            return _ok(boundary)

    def _cancel_native(self, db, connection, call_id, cancel_id):
        call = self._call(db, connection, call_id)
        old = db.execute("SELECT * FROM cancellations WHERE cancel_id=?", (cancel_id,)).fetchone()
        if old is not None:
            if old["call_id"] != call_id:
                raise BatchConflict("Cancellation belongs to another call.")
            return decode(old["result"])
        snapshot = decode(call["state"])
        accepted = snapshot["status"] not in _TERMINAL
        if accepted:
            state, callbacks = self._model(db, connection), []
            previous = self._clock(state)
            snapshot = self.model.cancel(state, call_id, lambda body: callbacks.append((self._clock(state), _copy(body))))
            if callable(getattr(self.model, "advance_exact", None)) and self._clock(state) != previous:
                raise ValueError("Exact-clock models may change system time only through advance.")
            snapshot = self._observe_native(db, connection, snapshot, ["cancel", cancel_id])
            self._save_model(db, connection, state)
            self._callbacks(db, connection, ["cancel", cancel_id], callbacks, state)
        result = {"accepted": accepted, "snapshot": snapshot}
        db.execute("INSERT INTO cancellations VALUES(?,?,?)", (cancel_id, call_id, encode(result)))
        return result

    def _cancel_call(self, request, intent, recovering):
        params = request["params"]
        with self.store.database(write=True) as db:
            return _ok(self._cancel_native(db, params["connection_id"], params["call_id"], params["cancel_id"]))

    def _close(self, request, intent, recovering):
        params = request["params"]
        with self.store.database(write=True) as db:
            session = self._session(db, params["connection_id"])
            connection = session["connection_id"]
            if params["action"] == "disconnect":
                if session["disconnect_offset"] is not None:
                    return _ok({"disconnected": True, "terminated": bool(session["terminated"])})
                if self._pending_advance(db, session["system_id"]):
                    return error_result("unconfirmed", "advance_pending", "Reconcile the shared system's pending advance before disconnecting.")
                if any(decode(row[0])["status"] not in _TERMINAL for row in
                       db.execute("SELECT state FROM calls WHERE connection_id=?", (connection,))):
                    return error_result("unconfirmed", "call_pending", "Reconcile this connection's active calls before disconnecting.")
                db.execute("UPDATE sessions SET disconnected=1,disconnect_offset=COALESCE(disconnect_offset,?) WHERE connection_id=?",
                           (self._outbox_end(session), connection))
                return _ok({"disconnected": True, "terminated": bool(session["terminated"])})
            if self._model_connection(db, connection) != connection:
                return error_result("unsupported", "termination_not_owned", "A connected peer cannot terminate the shared simulation.")
            if session["disconnect_offset"] is not None:
                return error_result("rejected", "connection_closed", "A disconnected connection cannot terminate the shared simulation.")
            if db.execute("SELECT 1 FROM sessions WHERE system_id=? AND connection_id<>? AND disconnected=0",
                          (session["system_id"], connection)).fetchone():
                return error_result("unconfirmed", "shared_connections_active", "Disconnect the other logical connections before termination.")
            if self._pending_advance(db, session["system_id"]):
                return error_result("unconfirmed", "advance_pending", "Reconcile the shared system's pending advance before terminating.")
            db.execute("UPDATE sessions SET disconnected=1 WHERE connection_id=?", (connection,))
            for row in db.execute("SELECT call_id FROM calls WHERE connection_id=?", (params["connection_id"],)).fetchall():
                self._cancel_native(db, params["connection_id"], row["call_id"], _emission("terminate", session["system_id"], row["call_id"]))
            state = self._model(db, params["connection_id"])
            callbacks = [(self._clock(state), {"type": "request_closed", "request_id": row[0], "reason": "withdrawn"})
                         for row in db.execute("SELECT request_id FROM native_requests WHERE connection_id=? AND state='open'", (params["connection_id"],))]
            self._callbacks(db, params["connection_id"], ["method", request["id"]], callbacks, state)
            snapshots = [decode(row[0]) for row in db.execute("SELECT state FROM calls WHERE connection_id=?", (params["connection_id"],))]
            if any(value["status"] not in _TERMINAL or value["uncertainty"] for value in snapshots):
                db.execute("UPDATE sessions SET terminating=1 WHERE connection_id=?", (params["connection_id"],))
                result = error_result("unconfirmed", "termination_unconfirmed", "Original model calls are not all confirmed stopped.")
                result["value"] = {"disconnected": True, "terminated": False}
                return result
            db.execute("UPDATE sessions SET terminating=1,terminated=1 WHERE connection_id=?", (params["connection_id"],))
            return _ok({"disconnected": True, "terminated": True})
