"""Trusted, local-coordinator ingestion of immutable system evidence.

These functions record already journaled Adapter results; they do not contact an
Adapter, authorize calls, run programs, or infer call/measurement state. A sender
must be registered from its actual collection connection before accepting its
messages. There is one designated coordinator per system in this local ledger.
External histories whose positions are not locally known need a future import /
catch-up protocol and are explicitly unsupported here.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._definition_semantics import _Checker
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_run, json_copy,
    put_json, read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction
from .definition_validation import _embedded_schema_errors


class EvidenceError(ValueError):
    """Rejected evidence whose original journal and issue remain available."""

    def __init__(self, message, *, issue_id=None):
        super().__init__(message)
        self.issue_id = issue_id


class UnsupportedHistory(EvidenceError):
    """A valid remote boundary needs an unimplemented history import protocol."""


def _shape(value, required, optional=(), label="object"):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object.")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ValueError(f"{label}: missing fields {sorted(missing)}, unknown fields {sorted(unknown)}.")
    return value


def _choice(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{label} must be one of {', '.join(choices)}.")


def _boolean(value, label):
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean.")


def _integer(value, minimum, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}.")


def _clock(value, label, *, nullable=False):
    if value is None and nullable:
        return
    if value is None:
        raise ValueError(f"{label} must be a finite number.")
    finite_time(value)


def _boundary(value):
    _shape(value, ("position", "wall_time", "system_time"), label="Boundary")
    _integer(value["position"], 0, "Boundary.position")
    _clock(value["wall_time"], "Boundary.wall_time")
    _clock(value["system_time"], "Boundary.system_time", nullable=True)


def _schema(value, label):
    errors = list(_embedded_schema_errors(value))
    if errors:
        raise ValueError(f"{label}: invalid JSON Schema: {errors[0].message}")


def _value_issues(value, schema, label):
    checker = _Checker(None, None)
    return [{"path": issue.path, "message": issue.message, "schema_path": issue.schema_path}
            for issue in checker.value(value, schema, (), label, label)]


def _require_value(value, schema, label):
    issues = _value_issues(value, schema, label)
    if issues:
        raise ValueError(f"{label}: " + "; ".join(issue["message"] for issue in issues[:8]))


def _description(value):
    _shape(value, ("configuration_schema", "initialization_schema", "control_schema",
                   "open_modes", "cancel_call", "extensions"), label="Adapter description")
    for field in ("configuration_schema", "initialization_schema", "control_schema"):
        _schema(value[field], field)
    modes = value["open_modes"]
    if not isinstance(modes, list) or not modes:
        raise ValueError("Adapter open_modes must be a nonempty array.")
    for mode in modes:
        _choice(mode, ("create", "connect"), "open_modes")
    _boolean(value["cancel_call"], "cancel_call")
    if not isinstance(value["extensions"], dict):
        raise ValueError("Adapter extensions must be an object.")
    for name, extension in value["extensions"].items():
        _choice(name, ("snapshot", "restore", "fork", "coherent_snapshot", "simultaneous_requests", "atomic_calls",
                       "exact_system_clock"),
                "Adapter extension")
        _shape(extension, ("arguments_schema", "result_schema", "description"), label="Adapter extension")
        _schema(extension["arguments_schema"], name + ".arguments_schema")
        _schema(extension["result_schema"], name + ".result_schema")
        if not isinstance(extension["description"], str):
            raise ValueError("Extension description must be a string.")


def _snapshot(value):
    _shape(value, ("call_id", "status", "uncertainty", "uncertain_about", "result_status"),
           ("result", "error"), "CallSnapshot")
    text(value["call_id"], "call_id")
    _choice(value["status"], ("submitted", "accepted", "running", "succeeded", "rejected", "failed", "cancelled"),
            "CallSnapshot.status")
    _boolean(value["uncertainty"], "CallSnapshot.uncertainty")
    if not isinstance(value["uncertain_about"], list):
        raise ValueError("CallSnapshot.uncertain_about must be an array.")
    for reason in value["uncertain_about"]:
        _choice(reason, ("acceptance", "execution", "effects"), "CallSnapshot.uncertain_about")
    if bool(value["uncertain_about"]) != value["uncertainty"]:
        raise ValueError("CallSnapshot uncertainty and uncertain_about disagree.")
    _choice(value["result_status"], ("pending", "available", "incomplete", "unavailable"), "result_status")
    if ("result" in value) != (value["result_status"] == "available"):
        raise ValueError("CallSnapshot.result is required exactly when result_status is available.")
    if value["status"] in ("rejected", "failed", "cancelled") and value["result_status"] != "unavailable":
        raise ValueError("Non-success terminal CallSnapshot must have unavailable result_status.")
    if value["status"] in ("rejected", "failed") and "error" not in value:
        raise ValueError("Rejected/failed CallSnapshot requires error.")
    if "error" in value:
        error = _shape(value["error"], ("code", "message", "details"), label="CallError")
        _choice(error["code"], ("invalid_arguments", "forbidden", "request_closed", "reply_permission_revoked",
                                "identity_conflict", "unsupported", "backend_error", "protocol_error"), "CallError.code")
        if not isinstance(error["message"], str):
            raise ValueError("CallError.message must be a string.")


def validate_message_envelope(value):
    """Return a JSON copy after checking all seven wire body variants.

    Business values are checked against the stream's fixed interface during
    ingestion, where mismatches become evidence issues without erasing facts.
    """
    value = json_copy(value)
    _shape(value, ("message_id", "sender_id", "system_id", "sequence", "system_time", "payload"),
           label="MessageEnvelope")
    for field in ("message_id", "sender_id", "system_id"):
        text(value[field], field)
    _integer(value["sequence"], 1, "sequence")
    _clock(value["system_time"], "system_time", nullable=True)
    payload = value["payload"]
    if not isinstance(payload, dict):
        raise ValueError("MessageBody must be an object.")
    kind = payload.get("type")
    fields = {
        "operation_requested": (("operation", "request_id", "data"), ()),
        "call": (("call_id", "operation", "arguments"), ("request_id",)),
        "call_status": (("snapshot",), ()),
        "call_progress": (("call_id", "data"), ()),
        "call_result": (("call_id", "result"), ()),
        "event": (("event", "data"), ("call_id",)),
        "request_closed": (("request_id", "reason"), ()),
    }
    _choice(kind, tuple(fields), "MessageBody.type")
    required, optional = fields[kind]
    _shape(payload, ("type",) + required, optional, "MessageBody " + kind)
    for field in ("request_id", "call_id"):
        if field in payload:
            text(payload[field], field)
    # Interface names are arbitrary JSON object keys, including the empty key.
    for field in ("operation", "event"):
        if field in payload and not isinstance(payload[field], str):
            raise ValueError(f"{field} must be a string.")
    if kind == "call_status":
        _snapshot(payload["snapshot"])
    elif kind == "request_closed":
        _choice(payload["reason"], ("answered", "withdrawn", "expired"), "request_closed.reason")
    return value


def _request(db, journal_id, method):
    from ._evaluation_requests import _read_request

    request = _read_request(db, text(journal_id, "journal_id"))
    if request["channel"] != "adapter" or request["method"] != method:
        raise ValueError(f"Expected a journaled Adapter {method} request.")
    terminal = request["terminal"]
    if terminal is None or terminal["outcome"] != "ok":
        raise ValueError(f"Adapter {method} must have a frozen successful result.")
    return request


def _connection(db, connection_id):
    row = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?",
                     (text(connection_id, "connection_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown connection {connection_id!r}.")
    return row


def _connection_view(db, row):
    result = dict(row)
    result["initial"] = read_json(db, result.pop("initial_blob"))
    for field in ("events", "adapter_description", "resolution", "session"):
        result[field] = json.loads(result.pop(field + "_json"))
    return result


def _record_view(db, row):
    return {**read_json(db, row["envelope_blob"]), "record_id": row["record_id"],
            "position": row["position"], "wall_time": row["wall_time"]}


def _guard(db, coordinator_id, system_id):
    system = db.execute("SELECT * FROM evaluation_systems WHERE system_id=?", (system_id,)).fetchone()
    if system["coordinator_id"] != text(coordinator_id, "coordinator_id"):
        raise IdentityConflict("The system is bound to a different designated coordinator.")
    return system


def _journal_connection(db, request):
    connection = _connection(db, request["params"]["connection_id"])
    for field in ("connection_id", "evaluation_run_id", "environment_version"):
        if request[field] != connection[field]:
            raise IdentityConflict(f"Journal {field} disagrees with the connection's immutable binding.")
    return connection


_CALLBACK_DEPLOYMENT = "optpilot.callback-adapter-host.v1"


def _is_callback_binding(value):
    return (isinstance(value, dict) and isinstance(value.get("deployment"), dict)
            and value["deployment"].get("format") == _CALLBACK_DEPLOYMENT)


def _verified_callback_binding(request):
    marker = request["progress"].get("adapter_transport", {})
    binding = marker.get("binding")
    received = marker.get("received", {})
    if (not _is_callback_binding(binding) or not isinstance(binding.get("provider_id"), str)
            or not binding["provider_id"] or request["terminal"] is None
            or received.get("result_digest") != request_digest(request["terminal"])):
        raise IdentityConflict("A shared callback connection requires its original provider wire receipt.")
    return binding


def _created_connection(db, system_id):
    for connection in db.execute("SELECT * FROM evaluation_connections WHERE system_id=?", (system_id,)):
        environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
        if environment["mode"] == "create":
            return connection, environment
    return None, None


def _callback_creator(db, connection):
    creator, environment = _created_connection(db, connection["system_id"])
    if creator is None or not _is_callback_binding(json.loads(creator["resolution_json"])):
        return None, None, None
    binding = _verified_callback_binding(_request(db, creator["open_journal_id"], "open"))
    if (encode(binding) != creator["resolution_json"]
            or binding["deployment"].get("environment_version") != creator["environment_version"]):
        raise IdentityConflict("Callback provider differs from the original created system.")
    return creator, environment, binding


def _attempt(db, operation, evidence, *, run_id=None, system_id=None, sender_id=None):
    """Rollback a rejected batch but commit its issue in the outer transaction."""
    db.execute("SAVEPOINT evidence_ingestion")
    try:
        result = operation()
    except ValueError as error:
        db.execute("ROLLBACK TO evidence_ingestion")
        db.execute("RELEASE evidence_ingestion")
        issue_id = record_issue(db, "identity_conflict" if isinstance(error, IdentityConflict) else "invalid_evidence",
                                {**evidence, "error": str(error)}, evaluation_run_id=run_id,
                                system_id=system_id, sender_id=sender_id)
        cls = type(error) if isinstance(error, (IdentityConflict, EvidenceError)) else EvidenceError
        return None, cls(str(error), issue_id=issue_id)
    db.execute("RELEASE evidence_ingestion")
    return result, None


def _finish(result, error):
    if error is not None:
        raise error
    return result


def register_connection(store, *, open_journal_id, adapter_description, resolution, at=None):
    """Bind a successful journaled open result to its admitted Evaluation.

    The trusted caller supplies the actual Adapter description and backend
    resolution evidence. This records those facts; it does not perform startup.
    """
    description, resolution = json_copy(adapter_description), json_copy(resolution)
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        request = _request(db, open_journal_id, "open")

        def register():
            _description(description)
            if not isinstance(resolution, dict):
                raise ValueError("resolution must be an object.")
            run = get_run(db, request["evaluation_run_id"])
            if run["admitted_at"] is None:
                raise ValueError("Evaluation must be admitted before registering a connection.")
            evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
            if request["environment_version"] not in evaluation["environments"].values():
                raise ValueError("Open Environment is not declared by this Evaluation.")
            environment = fixed_definition(db, request["environment_version"], "Environment")["spec"]
            interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
            params = _shape(request["params"], ("mode", "config", "initial", "events"), label="open params")
            if params["mode"] != environment["mode"] or encode(params["config"]) != encode(environment["config"]):
                raise ValueError("Open mode/config must equal the fixed Environment.")
            if params["mode"] not in description["open_modes"]:
                raise ValueError("Adapter does not support the Environment open mode.")
            if not isinstance(params["events"], list) or any(not isinstance(event, str) or event not in interface["events"]
                                                           for event in params["events"]):
                raise ValueError("Open events must name available interface events.")
            if params["mode"] == "connect" and params["initial"] is not None:
                raise ValueError("Connect initial must be null.")
            _require_value(params["config"], description["configuration_schema"], "Environment.config")
            if params["mode"] == "create":
                _require_value(params["initial"], description["initialization_schema"], "open.initial")
            session = _shape(request["terminal"]["value"],
                             ("system_id", "connection_id", "coordinator_id", "clock_mode", "boundary"),
                             label="SystemSession")
            for field in ("system_id", "connection_id", "coordinator_id"):
                text(session[field], field)
            _choice(session["clock_mode"], ("external", "autonomous"), "clock_mode")
            _boundary(session["boundary"])
            existing = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=? OR open_journal_id=?",
                                  (session["connection_id"], open_journal_id)).fetchone()
            if existing:
                expected = {"open_journal_id": open_journal_id, "session": session, "adapter_description": description,
                            "resolution": resolution}
                old = _connection_view(db, existing)
                if any(encode(old[key]) != encode(value) for key, value in expected.items()):
                    raise IdentityConflict("Connection identity is already bound to different immutable open evidence.")
                return old
            system = db.execute("SELECT * FROM evaluation_systems WHERE system_id=?", (session["system_id"],)).fetchone()
            if system:
                if params["mode"] == "create":
                    raise IdentityConflict("A new create request must return a new independent system_id.")
                _guard(db, session["coordinator_id"], session["system_id"])
                if system["clock_mode"] != session["clock_mode"]:
                    raise IdentityConflict("System clock_mode is immutable.")
                known = system["last_position"]
            else:
                known = 0
            if session["boundary"]["position"] > known:
                raise UnsupportedHistory("Unsupported external history/catch-up boundary: reported position is not locally known.")
            creator, creator_environment, binding = _callback_creator(db, session) if system else (None, None, None)
            transport_binding = request["progress"].get("adapter_transport", {}).get("binding")
            if creator is not None or _is_callback_binding(resolution) or _is_callback_binding(transport_binding):
                verified = _verified_callback_binding(request)
                if encode(verified) != encode(resolution) or (creator is not None and encode(verified) != encode(binding)):
                    raise IdentityConflict("Shared callback open uses a different provider or deployment.")
                if params["mode"] == "create":
                    if verified["deployment"].get("environment_version") != request["environment_version"]:
                        raise IdentityConflict("Callback deployment does not match its create Environment.")
                elif creator is None:
                    raise UnsupportedHistory("Shared callback connect requires a known locally created system.")
                elif (creator["termination_confirmed_at"] is not None or params["config"] != {"system_id": session["system_id"]}
                      or creator_environment["environment_interface"] != environment["environment_interface"]
                      or set(json.loads(creator["events_json"])) != set(params["events"])):
                    raise IdentityConflict("Shared callback connect must preserve the created system, interface and event subscription.")
                if params["mode"] == "connect":
                    from ._evaluation_measurements import _task
                    from ._evaluation_schedules import _system_stop

                    for measurement in db.execute("""SELECT m.* FROM evaluation_measurements m
                        JOIN evaluation_connections c USING(connection_id) WHERE c.system_id=?
                        AND m.status IN ('preparing','running','closing')""", (session["system_id"],)):
                        if _system_stop(_task(db, measurement)[1]) is not None:
                            raise ValueError("Cannot connect another stream while an exact system-clock Stop owns the system.")
            if not system:
                local = {"position": 0, "wall_time": timestamp, "system_time": None}
                db.execute("""INSERT INTO evaluation_systems
                    (system_id,coordinator_id,clock_mode,boundary_json,first_seen_at) VALUES (?,?,?,?,?)""",
                           (session["system_id"], session["coordinator_id"], session["clock_mode"], encode(local), timestamp))
            db.execute("""INSERT INTO evaluation_connections
                (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,initial_blob,
                 events_json,adapter_description_json,resolution_json,session_json,opened_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (session["connection_id"], request["evaluation_run_id"], request["environment_version"],
                        session["system_id"], open_journal_id, put_json(db, params["initial"]), encode(params["events"]),
                        encode(description), encode(resolution), encode(session), timestamp))
            return _connection_view(db, _connection(db, session["connection_id"]))

        result, error = _attempt(db, register, {"open_journal_id": open_journal_id}, run_id=request["evaluation_run_id"])
    return _finish(result, error)


def register_message_stream(store, *, connection_id, sender_id, coordinator_id, at=None):
    """Register the actual collected sender; never infer its owner from messages."""
    sender_id = text(sender_id, "sender_id")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        connection = _connection(db, connection_id)

        def register():
            _guard(db, coordinator_id, connection["system_id"])
            old = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender_id,)).fetchone()
            if old:
                if any(old[key] != connection[key] for key in ("environment_version", "system_id")):
                    raise IdentityConflict("Sender identity belongs to another Environment or system.")
                return dict(old)
            if connection["disconnected_at"] is not None:
                raise ValueError("Cannot register a new sender through a disconnected connection.")
            db.execute("""INSERT INTO evaluation_message_streams
                (sender_id,environment_version,system_id,registration_connection_id,registered_at) VALUES (?,?,?,?,?)""",
                       (sender_id, connection["environment_version"], connection["system_id"], connection_id, timestamp))
            return dict(db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender_id,)).fetchone())

        result, error = _attempt(db, register, {"connection_id": connection_id, "sender_id": sender_id},
                                 run_id=connection["evaluation_run_id"], system_id=connection["system_id"])
    return _finish(result, error)


def register_callback_message_stream(store, *, connection_id, sender_id, coordinator_id, at=None):
    """Bind this connection's sender from authenticated callback host metadata."""
    sender_id = text(sender_id, "sender_id")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        connection = _connection(db, connection_id)

        def register():
            _guard(db, coordinator_id, connection["system_id"])
            creator, creator_environment, binding = _callback_creator(db, connection)
            if creator is None or connection["resolution_json"] != encode(binding):
                raise IdentityConflict("Callback stream requires the originally authenticated provider.")
            environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
            verified = _verified_callback_binding(_request(db, connection["open_journal_id"], "open"))
            if (verified != binding or environment["environment_interface"] != creator_environment["environment_interface"]
                    or set(json.loads(connection["events_json"])) != set(json.loads(creator["events_json"]))):
                raise IdentityConflict("Callback stream membership requires the same provider, interface and events.")
            old_member = db.execute("SELECT sender_id FROM evaluation_callback_stream_connections WHERE connection_id=?",
                                    (connection_id,)).fetchone()
            if old_member is not None and old_member["sender_id"] != sender_id:
                raise IdentityConflict("The callback connection already has a different sender.")
            stream = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender_id,)).fetchone()
            if stream is not None and (stream["registration_connection_id"] != connection_id
                    or any(stream[key] != connection[key] for key in ("environment_version", "system_id"))):
                raise IdentityConflict("Callback sender is already registered to a different connection.")
            if stream is None:
                db.execute("""INSERT INTO evaluation_message_streams
                    (sender_id,environment_version,system_id,registration_connection_id,registered_at) VALUES(?,?,?,?,?)""",
                           (sender_id, connection["environment_version"], connection["system_id"], connection_id, timestamp))
            if old_member is None:
                if connection["disconnected_at"] is not None:
                    raise IdentityConflict("Cannot establish new stream access for this callback connection.")
                db.execute("INSERT INTO evaluation_callback_stream_connections VALUES(?,?,?)",
                           (connection_id, sender_id, timestamp))
            return dict(db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender_id,)).fetchone())

        result, error = _attempt(db, register, {"connection_id": connection_id, "sender_id": sender_id},
                                 run_id=connection["evaluation_run_id"], system_id=connection["system_id"])
    return _finish(result, error)


def _callback_collection(db, connection_id):
    row = db.execute("SELECT sender_id FROM evaluation_callback_stream_connections WHERE connection_id=?",
                     (connection_id,)).fetchone()
    return None if row is None else row["sender_id"]


def _stream_visible(db, connection, stream):
    """Test source visibility while retaining the stream's original Environment."""
    return (stream is not None and stream["system_id"] == connection["system_id"]
            and stream["environment_version"] == connection["environment_version"])


def _callback_echo(db, stream, envelope, old, callback_sender):
    from ._evaluation_calls import _intent

    if (old is None or envelope["payload"]["type"] != "call"
            or _callback_collection(db, stream["registration_connection_id"]) != callback_sender):
        return False
    journal = _intent(db, envelope["payload"]["call_id"])
    if journal is None:
        return False
    receipt = journal["progress"].get("call_submission", {})
    return (journal["method"] == "submit_call" and journal["connection_id"] == stream["registration_connection_id"]
            and journal["params"].get("connection_id") == journal["connection_id"]
            and receipt.get("record_id") == old["record_id"]
            and encode(journal["params"].get("message")) == encode(envelope))


_CALLBACK_REFERENCE_FIELDS = ("message_ids_field", "source_ids_field", "source_event", "identity_field")


def _callback_reference_target(db, connection_id, declaration, source_id, before):
    matches = db.execute("""SELECT r.message_id FROM evaluation_callback_source_event_ids e
        JOIN evaluation_message_records r USING(record_id)
        WHERE e.connection_id=? AND e.event=? AND e.identity_field=? AND e.native_id=? AND e.position<?
        LIMIT 2""", (connection_id, declaration["source_event"], declaration["identity_field"],
                     source_id, before)).fetchall()
    if len(matches) != 1:
        raise IdentityConflict("Callback source ID does not identify a unique earlier event in this provider stream.")
    return matches[0]["message_id"]


def _callback_public_body(db, connection_id, source, body, events, position):
    native_body = json_copy(source["payload"])
    if not isinstance(native_body, dict):
        raise ValueError("Native callback source payload must be an object.")
    references = events.get(body.get("event"), {}).get("source_references", []) if body["type"] == "event" else []
    if not references:
        if "resolved_references" in source:
            raise ValueError("Callback source cannot claim undeclared resolved references.")
        if body["type"] in ("operation_requested", "request_closed"):
            text(native_body.get("request_id"), "native request_id")
            native_body["request_id"] = body["request_id"]
        return native_body

    mappings = source.get("resolved_references")
    if not isinstance(mappings, list) or len(mappings) != len(references):
        raise ValueError("Callback source must include every declared resolved reference.")
    raw_data = native_body.get("data")
    if not isinstance(raw_data, dict):
        raise ValueError("Native callback references require an object payload.")
    public_data = dict(raw_data)
    for reference, mapping in zip(references, mappings):
        _shape(mapping, (*_CALLBACK_REFERENCE_FIELDS, "source_ids", "message_ids"), label="resolved callback reference")
        if any(mapping[key] != reference[key] for key in _CALLBACK_REFERENCE_FIELDS):
            raise IdentityConflict("Resolved callback reference differs from its Event declaration.")
        output_field = reference["message_ids_field"]
        native_field = reference["source_ids_field"]
        if output_field in raw_data:
            raise IdentityConflict("Native callback cannot supply the resolved message ID field.")
        source_ids = raw_data.get(native_field)
        if (not isinstance(source_ids, list) or any(not isinstance(value, str) or not value for value in source_ids)
                or len(set(source_ids)) != len(source_ids) or mapping["source_ids"] != source_ids):
            raise IdentityConflict("Resolved callback source IDs differ from the raw native payload.")
        resolved = [_callback_reference_target(db, connection_id, reference, native_id, position)
                    for native_id in source_ids]
        if mapping["message_ids"] != resolved:
            raise IdentityConflict("Resolved callback message IDs differ from the earlier source events in this provider stream.")
        del public_data[native_field]
        public_data[output_field] = resolved
    native_body["data"] = public_data
    return native_body


def _raw_source(source):
    # The native payload is global to the provider, while its resolved IDs
    # belong to one collection stream.
    return encode({key: value for key, value in source.items() if key != "resolved_references"})


def _retain_callback_source(db, connection_id, provider_id, source, record, identity_fields):
    source_id, raw = source["source_id"], _raw_source(source)
    original = db.execute("""SELECT raw_json FROM evaluation_callback_source_originals
        WHERE provider_id=? AND source_id=?""", (provider_id, source_id)).fetchone()
    if original is None:
        db.execute("INSERT INTO evaluation_callback_source_originals VALUES (?,?,?)", (provider_id, source_id, raw))
    elif original["raw_json"] != raw:
        raise IdentityConflict("Native callback source identity is already bound to different content.")

    references = encode(source["resolved_references"]) if "resolved_references" in source else None
    content = (provider_id, record["record_id"], record["position"], references)
    association = db.execute("""SELECT provider_id,record_id,position,references_json
        FROM evaluation_callback_source_associations WHERE connection_id=? AND source_id=?""",
        (connection_id, source_id)).fetchone()
    if association is not None:
        if tuple(association) != content:
            raise IdentityConflict("Native callback source identity maps to different evidence in one stream.")
        return
    if db.execute("SELECT 1 FROM evaluation_callback_source_associations WHERE record_id=?",
                  (record["record_id"],)).fetchone():
        raise IdentityConflict("Native callback source identity maps to different evidence in one stream.")
    db.execute("""INSERT INTO evaluation_callback_source_associations
        (connection_id,source_id,provider_id,record_id,position,references_json) VALUES (?,?,?,?,?,?)""",
        (connection_id, source_id, *content))
    payload = source["payload"]
    if payload["type"] == "event" and isinstance(payload.get("data"), dict):
        event, data = payload["event"], payload["data"]
        db.executemany("INSERT INTO evaluation_callback_source_event_ids VALUES (?,?,?,?,?,?)",
            ((connection_id, event, field, data[field], record["position"], record["record_id"])
             for field in sorted(identity_fields.get(event, ())) if isinstance(data.get(field), str)))


def record_callback_sources(store, poll_journal_id, metadata, *, coordinator_id):
    """Retain trusted native associations beside the exact ingested poll."""
    metadata = json_copy(metadata)
    _shape(metadata, ("provider_id", "connection_id", "system_id", "messages"), label="callback sources")
    with database(store) as db, transaction(db):
        request = _request(db, poll_journal_id, "poll")
        connection = _journal_connection(db, request)
        connection_id, system_id = connection["connection_id"], connection["system_id"]
        _guard(db, coordinator_id, system_id)
        binding = _verified_callback_binding(request)
        sender = _callback_collection(db, connection_id)
        receipt = request["progress"].get("record_ingestion")
        if (encode(binding) != connection["resolution_json"] or receipt is None or sender is None
                or (metadata["provider_id"], metadata["connection_id"], metadata["system_id"])
                != (binding["provider_id"], connection_id, system_id)):
            raise IdentityConflict("Callback sources require this provider's exact committed poll.")
        retained = {"metadata": metadata, "record_ids": receipt["record_ids"]}
        old = request["progress"].get("callback_sources")
        if old is not None:
            if encode(old) != encode(retained):
                raise IdentityConflict("Callback source evidence is already fixed.")
            return old
        envelopes = request["terminal"]["value"]["messages"]
        if not isinstance(metadata["messages"], list) or len(metadata["messages"]) != len(envelopes):
            raise ValueError("Callback sources must cover the exact poll messages.")
        if len(receipt["record_ids"]) != len(envelopes):
            raise IdentityConflict("Callback source evidence must match this poll's committed record prefix.")

        events = None
        for item, envelope, record_id in zip(metadata["messages"], envelopes, receipt["record_ids"]):
            _shape(item, ("message_id", "source"), label="callback source entry")
            if item["message_id"] != envelope["message_id"]:
                raise IdentityConflict("Callback source identifies a different original message.")
            source = item["source"]
            body = envelope["payload"]
            if body["type"] not in ("operation_requested", "request_closed", "event"):
                if source is not None:
                    raise ValueError("Only native callbacks may claim a callback source.")
                continue
            if events is None:
                creator, creator_environment, _ = _callback_creator(db, connection)
                interface = fixed_definition(db, creator_environment["environment_interface"], "EnvironmentInterface")
                events, identity_fields = interface["spec"]["events"], {}
                for event in events.values():
                    for ref in event.get("source_references", ()):
                        identity_fields.setdefault(ref["source_event"], set()).add(ref["identity_field"])
            record = db.execute("""SELECT r.record_id,r.position FROM evaluation_message_records r
                JOIN evaluation_message_streams s ON s.sender_id=r.sender_id
                WHERE r.record_id=? AND r.message_id=? AND r.system_id=? AND r.sender_id=?
                AND s.registration_connection_id=?""", (record_id, item["message_id"], system_id, sender,
                                                        connection_id)).fetchone()
            if record is None:
                raise IdentityConflict("Callback metadata is not bound to this poll's registered stream record.")
            _shape(source, ("source_id", "model_connection_id", "system_time", "payload"),
                   optional=("resolved_references",), label="native callback source")
            text(source["source_id"], "source_id")
            _clock(source["system_time"], "source.system_time", nullable=True)
            native_body = _callback_public_body(db, connection_id, source, body, events, record["position"])
            if (source["model_connection_id"] != creator["connection_id"]
                    or source["system_time"] != envelope["system_time"] or encode(native_body) != encode(body)):
                raise IdentityConflict("Native callback association differs from its translated envelope.")
            _retain_callback_source(db, connection_id, binding["provider_id"], source, record, identity_fields)

        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                   (encode({**request["progress"], "callback_sources": retained}), poll_journal_id))
        return retained


def _callback_poll(db, request, connection, value):
    from ._batch_coordinator import _offset

    if not _is_callback_binding(json.loads(connection["resolution_json"])):
        return None
    sender = _callback_collection(db, connection["connection_id"])
    binding = _verified_callback_binding(request)
    if sender is None or encode(binding) != connection["resolution_json"]:
        raise IdentityConflict("Callback poll requires the authenticated collection and its original provider.")
    cursor = {"provider_id": binding["provider_id"], "connection_id": connection["connection_id"], "cursor_kind": "callback"}
    start = _offset(request["params"]["after"], **cursor)
    stop = _offset(value["cursor"], **cursor)
    if stop - start != len(value["messages"]) or value["gap"]:
        raise UnsupportedHistory("Callback poll must return the complete retained connection prefix page.")
    return sender


def _business_issues(db, connection, envelope, interface):
    body = envelope["payload"]
    kind = body["type"]
    issues = []
    operation = None
    call_id = body.get("call_id") or body.get("snapshot", {}).get("call_id")
    if kind in ("operation_requested", "call"):
        operation = body["operation"]
    elif kind in ("call_status", "call_progress", "call_result"):
        call = db.execute("""SELECT c.operation,n.connection_id,n.environment_version,n.system_id FROM evaluation_calls c
            JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
            JOIN evaluation_connections n ON n.connection_id=m.connection_id WHERE c.call_id=?""", (call_id,)).fetchone()
        if (call and call["system_id"] == connection["system_id"]
                and call["environment_version"] == connection["environment_version"]):
            operation = call["operation"]
        else:
            previous = db.execute("""SELECT r.envelope_blob FROM evaluation_message_records r
                JOIN evaluation_message_streams s ON s.sender_id=r.sender_id
                WHERE r.call_id=? AND r.system_id=? AND s.environment_version=? AND r.payload_type='call'
                ORDER BY r.position LIMIT 1""", (call_id, connection["system_id"], connection["environment_version"])).fetchone()
            if previous:
                operation = read_json(db, previous["envelope_blob"])["payload"]["operation"]
            else:
                issues.append({"kind": "unresolved_call", "call_id": call_id,
                               "message": "No known call operation in this Environment/system; business schema not checked."})
    if operation is not None:
        declared = interface["operations"].get(operation)
        if declared is None:
            issues.append({"kind": "business_schema", "message": f"Unknown operation {operation!r}."})
        else:
            if kind == "operation_requested":
                if declared["call_mode"] == "proactive":
                    issues.append({"kind": "business_schema", "message": "Proactive operation cannot issue decision requests."})
                value, schema = body["data"], declared.get("request_data_schema", {"type": "null"})
            elif kind == "call":
                mode = declared["call_mode"]
                if (mode == "on_request" and "request_id" not in body) or (mode == "proactive" and "request_id" in body):
                    issues.append({"kind": "business_schema", "message": "Call request_id is incompatible with operation call_mode."})
                value, schema = body["arguments"], declared["arguments_schema"]
            elif kind == "call_progress":
                value, schema = body["data"], declared.get("progress_schema", False)
            elif kind == "call_result":
                value, schema = body["result"], declared["result_schema"]
            elif "result" in body["snapshot"]:
                value, schema = body["snapshot"]["result"], declared["result_schema"]
            else:
                return issues
            issues.extend({"kind": "business_schema", **issue} for issue in _value_issues(value, schema, operation))
    if kind == "event":
        declared = interface["events"].get(body["event"])
        if declared is None:
            issues.append({"kind": "business_schema", "message": f"Unknown event {body['event']!r}."})
        else:
            issues.extend({"kind": "business_schema", **issue}
                          for issue in _value_issues(body["data"], declared["schema"], body["event"]))
    return issues


def _append_local_message(db, connection_id, envelope, *, coordinator_id, at=None):
    """Append a Core-owned message in the caller's transaction.

    The trusted dispatcher supplies its registered sender identity. This helper
    shares the system's evidence order and replay identities with poll ingestion;
    it neither sends the message nor claims remote acceptance. Callers commit the
    message together with their outgoing request and recovery receipt. An error
    must roll back that whole transaction (or its enclosing savepoint).
    """
    envelope = validate_message_envelope(envelope)
    timestamp = finite_time(at)
    connection = _connection(db, connection_id)
    system = _guard(db, coordinator_id, connection["system_id"])
    stream = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?",
                        (envelope["sender_id"],)).fetchone()
    if stream is None:
        raise ValueError("The Core message sender must be registered before appending intent.")
    if (envelope["system_id"] != connection["system_id"]
        or any(stream[key] != connection[key] for key in ("system_id", "environment_version"))):
        raise IdentityConflict("Message claims a system/Environment different from its registered stream.")
    if _callback_collection(db, connection_id) == stream["sender_id"]:
        raise IdentityConflict("Core intent cannot use the callback provider's sender.")
    old = db.execute("SELECT * FROM evaluation_message_records WHERE message_id=?",
                     (envelope["message_id"],)).fetchone()
    if old is not None:
        if encode(read_json(db, old["envelope_blob"])) != encode(envelope):
            raise IdentityConflict("message_id is already bound to different envelope content.")
        return _record_view(db, old)
    if envelope["sequence"] > 2**63 - 1 or system["last_position"] == 2**63 - 1:
        raise UnsupportedHistory("Local message sequence/position exceeds this ledger's SQLite integer capacity.")
    if envelope["sequence"] != stream["last_processed_sequence"] + 1:
        raise IdentityConflict("A new Core message must use the next sequence of its registered stream.")
    if connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None:
        raise ValueError("Cannot append new Core intent through a closed connection.")
    current_boundary = json.loads(system["boundary_json"])
    _boundary(current_boundary)
    if timestamp < max(connection["opened_at"], stream["registered_at"], current_boundary["wall_time"]):
        raise ValueError("Local intent cannot precede its connection, sender registration or recorded system boundary.")
    environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
    interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
    issues = _business_issues(db, connection, envelope, interface)
    if issues:
        raise ValueError("Core message does not satisfy its fixed EnvironmentInterface: " + encode(issues))
    position, record_id = system["last_position"] + 1, "record-" + uuid4().hex
    body = envelope["payload"]
    db.execute("""INSERT INTO evaluation_message_records
        (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type,call_id,request_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
               (record_id, connection["system_id"], position, timestamp, envelope["message_id"], envelope["sender_id"],
                envelope["sequence"], put_json(db, envelope), body["type"],
                body.get("call_id") or body.get("snapshot", {}).get("call_id"), body.get("request_id")))
    db.execute("UPDATE evaluation_message_streams SET last_processed_sequence=? WHERE sender_id=?",
               (envelope["sequence"], envelope["sender_id"]))
    local = {"position": position, "wall_time": timestamp, "system_time": None}
    db.execute("UPDATE evaluation_systems SET last_position=?,boundary_json=? WHERE system_id=?",
               (position, encode(local), connection["system_id"]))
    return _record_view(db, db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?",
                                      (record_id,)).fetchone())


def ingest_poll(store, *, poll_journal_id, coordinator_id, received_at=None, compact_callback=False):
    """Atomically ingest a successful poll and advance its connection cursor.

    A receipt on the immutable request makes retries return the original record
    identities, boundary and issues even after later polls. Reported boundaries
    remain separate; delayed reported clocks are never presented as current.
    Explicit gaps retain exact observed endpoints and unknown control-log
    completeness. Consumers must resolve these issues before relying on evidence.
    """
    timestamp = finite_time(received_at)
    with database(store) as db, transaction(db):
        request = _request(db, poll_journal_id, "poll")
        connection = _connection(db, request["connection_id"])

        def ingest():
            params = _shape(request["params"], ("connection_id", "after", "limit"), label="poll params")
            _journal_connection(db, request)
            system = _guard(db, coordinator_id, connection["system_id"])
            if params["after"] is not None and not isinstance(params["after"], str):
                raise ValueError("Poll after must be a string or null.")
            _integer(params["limit"], 1, "poll limit")
            if "record_ingestion" in request["progress"]:
                return request["progress"]["record_ingestion"]
            current_boundary = json.loads(system["boundary_json"])
            _boundary(current_boundary)
            if timestamp < max(current_boundary["wall_time"], request["accepted_at"], request["terminal_at"]):
                raise ValueError("Poll ingestion cannot precede its saved response or recorded system boundary.")
            if params["after"] != connection["poll_cursor"]:
                raise IdentityConflict("Poll after does not match the committed connection cursor.")
            if connection["disconnected_at"] is not None and request["accepted_at"] > connection["disconnected_at"]:
                raise ValueError("Poll was accepted after this connection was disconnected.")
            value = _shape(request["terminal"]["value"], ("messages", "cursor", "gap", "boundary"), label="poll result")
            if not isinstance(value["messages"], list) or len(value["messages"]) > params["limit"]:
                raise ValueError("Poll messages must be an array within the requested limit.")
            if not isinstance(value["cursor"], str):
                raise ValueError("Poll cursor must be a string.")
            _boolean(value["gap"], "poll gap")
            _boundary(value["boundary"])
            callback_sender = _callback_poll(db, request, connection, value)
            environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
            interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
            position, record_ids, issue_ids, discontinuities = system["last_position"], [], [], []
            for raw in value["messages"]:
                envelope = validate_message_envelope(raw)
                if envelope["sequence"] > 2**63 - 1:
                    raise UnsupportedHistory("Unsupported sender sequence outside this ledger's SQLite integer range.")
                stream = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (envelope["sender_id"],)).fetchone()
                if stream is None:
                    raise ValueError(f"Unregistered sender {envelope['sender_id']!r}; collection identity must be registered first.")
                old = db.execute("SELECT * FROM evaluation_message_records WHERE message_id=?", (envelope["message_id"],)).fetchone()
                if callback_sender is None:
                    authorized = (stream["environment_version"] == connection["environment_version"]
                                  and _callback_collection(db, stream["registration_connection_id"]) != stream["sender_id"])
                else:
                    authorized = (stream["environment_version"] == connection["environment_version"] and (
                        stream["sender_id"] == callback_sender or _callback_echo(db, stream, envelope, old, callback_sender)))
                if not authorized or envelope["system_id"] != connection["system_id"] or stream["system_id"] != connection["system_id"]:
                    raise IdentityConflict("Message claims a system/Environment different from its registered collection stream.")
                if old:
                    if encode(read_json(db, old["envelope_blob"])) != encode(envelope):
                        raise IdentityConflict("message_id is already bound to different envelope content.")
                    record_ids.append(old["record_id"])
                    continue
                old = db.execute("SELECT * FROM evaluation_message_records WHERE sender_id=? AND sequence=?",
                                 (envelope["sender_id"], envelope["sequence"])).fetchone()
                if old:
                    raise IdentityConflict("Sender sequence is already bound to another message_id.")
                previous = stream["last_processed_sequence"]
                if envelope["sequence"] <= previous:
                    raise IdentityConflict("New message sequence precedes the stream's last processed sequence.")
                if envelope["sequence"] != previous + 1:
                    if not value["gap"]:
                        raise ValueError("Unexplained forward sequence jump requires explicit poll gap evidence.")
                    discontinuities.append({"sender_id": envelope["sender_id"], "previous_sequence": previous,
                                            "observed_sequence": envelope["sequence"]})
                position += 1
                if position > 2**63 - 1:
                    raise UnsupportedHistory("Unsupported position beyond this ledger's SQLite integer capacity.")
                record_id = "record-" + uuid4().hex
                body = envelope["payload"]
                db.execute("""INSERT INTO evaluation_message_records
                    (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type,call_id,request_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                           (record_id, connection["system_id"], position, timestamp, envelope["message_id"], envelope["sender_id"],
                            envelope["sequence"], put_json(db, envelope), body["type"],
                            body.get("call_id") or body.get("snapshot", {}).get("call_id"), body.get("request_id")))
                db.execute("UPDATE evaluation_message_streams SET last_processed_sequence=? WHERE sender_id=?",
                           (envelope["sequence"], envelope["sender_id"]))
                record_ids.append(record_id)
                for issue in _business_issues(db, connection, envelope, interface):
                    issue_ids.append(record_issue(db, issue["kind"], {**issue, "record_id": record_id,
                                                   "poll_journal_id": poll_journal_id},
                                                   evaluation_run_id=connection["evaluation_run_id"],
                                                   system_id=connection["system_id"], sender_id=envelope["sender_id"]))
            if value["boundary"]["position"] > position:
                raise UnsupportedHistory("Unsupported external history/catch-up boundary: reported position is not locally known.")
            local = {"position": position, "wall_time": timestamp, "system_time": None}
            if value["gap"]:
                issue_ids.append(record_issue(db, "poll_gap", {
                    "poll_journal_id": poll_journal_id, "connection_id": connection["connection_id"],
                    "after": params["after"], "cursor": value["cursor"], "reported_boundary": value["boundary"],
                    "ingestion_boundary": local, "discontinuities": discontinuities,
                    "control_completeness": "unknown", "events": json.loads(connection["events_json"]),
                }, evaluation_run_id=connection["evaluation_run_id"], system_id=connection["system_id"]))
            receipt = {"record_ids": record_ids, "cursor": value["cursor"], "reported_boundary": value["boundary"],
                       "ingestion_boundary": local, "issue_ids": issue_ids}
            if compact_callback:
                from ._evaluation_callback_proofs import record_compact_poll

                record_compact_poll(db, request, receipt, coordinator_id=coordinator_id)
            elif callback_sender is not None and db.execute(
                    "SELECT 1 FROM evaluation_callback_poll_proofs WHERE connection_id=? LIMIT 1",
                    (connection["connection_id"],)).fetchone() is not None:
                raise ValueError("A compact Callback connection requires a proof for every poll.")
            db.execute("UPDATE evaluation_systems SET last_position=?,boundary_json=? WHERE system_id=?",
                       (position, encode(local), connection["system_id"]))
            db.execute("UPDATE evaluation_connections SET poll_cursor=? WHERE connection_id=?",
                       (value["cursor"], connection["connection_id"]))
            progress = {**request["progress"], "record_ingestion": receipt}
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), poll_journal_id))
            return receipt

        result, error = _attempt(db, ingest, {"poll_journal_id": poll_journal_id},
                                 run_id=connection["evaluation_run_id"], system_id=connection["system_id"])
    return _finish(result, error)


def close_connection(store, *, close_journal_id, coordinator_id, at=None):
    """Record only the disconnect/termination facts confirmed by a close result."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        request = _request(db, close_journal_id, "close")
        connection = _connection(db, request["connection_id"])

        def close():
            params = _shape(request["params"], ("connection_id", "action"), label="close params")
            _choice(params["action"], ("disconnect", "terminate"), "close action")
            _journal_connection(db, request)
            _guard(db, coordinator_id, connection["system_id"])
            value = _shape(request["terminal"]["value"], ("disconnected", "terminated"), label="close result")
            for field in ("disconnected", "terminated"):
                _boolean(value[field], "close " + field)
            db.execute("""UPDATE evaluation_connections SET
                disconnected_at=CASE WHEN ? THEN COALESCE(disconnected_at,?) ELSE disconnected_at END,
                termination_confirmed_at=CASE WHEN ? THEN COALESCE(termination_confirmed_at,?) ELSE termination_confirmed_at END
                WHERE connection_id=?""",
                       (value["disconnected"], timestamp, value["terminated"], timestamp, connection["connection_id"]))
            return _connection_view(db, _connection(db, connection["connection_id"]))

        result, error = _attempt(db, close, {"close_journal_id": close_journal_id},
                                 run_id=connection["evaluation_run_id"], system_id=connection["system_id"])
    return _finish(result, error)


def read_connection(store, connection_id):
    """Read trusted ledger facts; this is not a Candidate permission endpoint."""
    with database(store) as db:
        db.execute("BEGIN")
        return _connection_view(db, _connection(db, connection_id))


def read_message_records(store, system_id, *, after=0):
    """Read immutable records in this system's local position order."""
    text(system_id, "system_id")
    _integer(after, 0, "after")
    with database(store) as db:
        db.execute("BEGIN")
        rows = db.execute("SELECT * FROM evaluation_message_records WHERE system_id=? AND position>? ORDER BY position",
                          (system_id, after)).fetchall()
        return [_record_view(db, row) for row in rows]
