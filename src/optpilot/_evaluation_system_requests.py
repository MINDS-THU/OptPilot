"""Durable system requests and opaque response rights for a trusted coordinator.

Only saved Adapter messages create/close requests. Allocation does not perform
control changes: replacement needs an already confirmed revocation of the old
control assignment. The service journal may freeze an allocation receipt in the
same transaction, so a lost method reply never repeats a committed allocation.
"""

from __future__ import annotations

import json
import secrets

from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _guard, _integer, _record_view, _require_value, _shape, _stream_visible
from ._evaluation_requests import _read_request
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run, json_copy,
    read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction


class UnsupportedTransfer(ValueError):
    """The old response right has no confirmed physical revocation barrier."""


class ReplyPermissionError(ValueError):
    """Bounded public refusal code; detailed evidence stays in Core."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _get_system_request(db, system_id, request_id):
    row = db.execute("SELECT * FROM evaluation_system_requests WHERE system_id=? AND request_id=?",
                     (text(system_id, "system_id"), text(request_id, "request_id"))).fetchone()
    if row is None:
        raise ValueError("Unknown system request.")
    return row


def _original(db, row):
    record = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?",
                        (row["original_record_id"],)).fetchone()
    value = _record_view(db, record)
    payload = value["payload"]
    if (value["system_id"] != row["system_id"] or payload.get("type") != "operation_requested"
        or payload.get("request_id") != row["request_id"] or payload.get("operation") != row["operation"]):
        raise ValueError("System request original record integrity failure.")
    return value


def _binding(db, measurement, actor):
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    candidate = fixed_definition(db, measurement["candidate_version"], "Candidate")["spec"]
    implementation = next(item for item in candidate["implementations"] if item["task"] == instance["task"])
    return task, implementation["bindings"][actor["binding"]]


def _started(db, actor_id, measurement_id):
    for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' ORDER BY sequence", (actor_id,)):
        payload = read_json(db, row["envelope_blob"])["payload"]
        if payload["type"] == "measurement_started" and payload["measurement_id"] == measurement_id:
            return True
    return False


def _eligible(db, row, *, evaluation_run_id=None):
    if row["state"] != "open":
        return []
    result = []
    assignments = db.execute("""SELECT a.* FROM evaluation_control_assignments a
        JOIN evaluation_measurements m ON m.measurement_id=a.measurement_id
        JOIN evaluation_connections c ON c.connection_id=m.connection_id
        WHERE c.system_id=? AND m.status='running'
        AND (? IS NULL OR m.evaluation_run_id=?)
        AND m.context_computation_id IS NOT NULL AND a.active=1
        AND a.confirmed_boundary_json IS NOT NULL AND a.pending_journal_id IS NULL
        AND c.disconnected_at IS NULL AND c.termination_confirmed_at IS NULL
        ORDER BY a.measurement_id,a.source_key""", (row["system_id"], evaluation_run_id, evaluation_run_id))
    original = _request_stream(db, row)
    for assignment in assignments:
        measurement = _get_measurement(db, assignment["measurement_id"])
        if not _stream_visible(db, measurement, original):
            continue
        actor = get_actor(db, assignment["actor_run_id"])
        run = get_run(db, measurement["evaluation_run_id"])
        candidate = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (actor["candidate_run_id"],)).fetchone()
        if (actor["role"] != "candidate" or actor["activity_ended_at"] is not None or candidate is None
            or candidate["close_requested_at"] is not None or candidate["closed_at"] is not None
            or run["activity_ended_at"] is not None or run["sealed_at"] is not None):
            continue
        task, binding = _binding(db, measurement, actor)
        if binding["kind"] == "program":
            if not _started(db, actor["run_id"], measurement["measurement_id"]):
                continue
            decisions = binding["decisions"]
        else:
            if binding["invoke"]["when"] != "on_request":
                continue
            decisions = [binding["decision"]]
        scope = json.loads(assignment["granted_scope_json"])
        for name in decisions:
            decision = task["decisions"][name]
            if (name in scope["decisions"] and row["operation"] in decision["operations"]
                and decision["call_mode"] in ("on_request", "both")):
                result.append({"measurement_id": measurement["measurement_id"], "role": "candidate", "decision": name})
    return result


def _request_view(db, row, *, evaluation_run_id=None):
    return {"system_id": row["system_id"], "request_id": row["request_id"], "operation": row["operation"],
            "data": _original(db, row)["payload"]["data"], "record_id": row["original_record_id"],
            "state": row["state"], **({"reason": row["reason"]} if row["state"] == "closed" else {}),
            "revision": row["revision"], "target": json.loads(row["target_json"]) if row["target_json"] else None,
            "eligible": _eligible(db, row, evaluation_run_id=evaluation_run_id)}


def _request_stream(db, row):
    return db.execute("""SELECT s.* FROM evaluation_message_streams s JOIN evaluation_message_records r USING(sender_id)
                         WHERE r.record_id=?""", (row["original_record_id"],)).fetchone()


def _conflict(db, row, message, attempted):
    issue = record_issue(db, "system_request_identity_conflict", {
        "system_id": row["system_id"], "request_id": row["request_id"], "message": message, "attempted": attempted,
    }, system_id=row["system_id"])
    return IdentityConflict(message, issue_id=issue)


def _latest_time(db, row):
    times = [float(_original(db, row)["wall_time"])]
    for handle in db.execute("SELECT issued_at,revoked_at FROM evaluation_reply_handles WHERE system_id=? AND request_id=?",
                             (row["system_id"], row["request_id"])):
        times.extend(value for value in handle if value is not None)
    return max(times)


def ingest_system_request(store, record_id, *, coordinator_id, at=None):
    """Apply a saved request/open or close message; never use a poll-end cut."""
    conflict = None
    with database(store) as db, transaction(db):
        record = db.execute("""SELECT r.*,s.environment_version FROM evaluation_message_records r
            JOIN evaluation_message_streams s ON s.sender_id=r.sender_id WHERE r.record_id=?""",
                            (text(record_id, "record_id"),)).fetchone()
        if record is None:
            raise ValueError("Unknown original MessageRecord.")
        _guard(db, coordinator_id, record["system_id"])
        envelope = _record_view(db, record)
        payload = envelope["payload"]
        if payload["type"] not in ("operation_requested", "request_closed"):
            raise ValueError("Expected operation_requested or request_closed evidence.")
        row = db.execute("SELECT * FROM evaluation_system_requests WHERE system_id=? AND request_id=?",
                         (record["system_id"], payload["request_id"])).fetchone()
        if payload["type"] == "operation_requested":
            if row is not None:
                if row["original_record_id"] != record_id:
                    conflict = _conflict(db, row, "A system request identity cannot be reused by another original record.", {"record_id": record_id})
            else:
                environment = fixed_definition(db, record["environment_version"], "Environment")["spec"]
                interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
                operation = interface["operations"].get(payload["operation"])
                if operation is None or operation["call_mode"] not in ("on_request", "both"):
                    raise ValueError("The operation does not permit system requests.")
                _require_value(payload["data"], operation.get("request_data_schema", {"type": "null"}), "request.data")
                if finite_time(at) < record["wall_time"]:
                    raise ValueError("Request ingestion cannot precede its original record.")
                db.execute("""INSERT INTO evaluation_system_requests
                    (system_id,request_id,environment_version,operation,original_record_id,state)
                    VALUES (?,?,?,?,?,'open')""", (record["system_id"], payload["request_id"], record["environment_version"],
                                                   payload["operation"], record_id))
        else:
            if row is None:
                raise ValueError("Ingest the original request before its closure.")
            if row["environment_version"] != record["environment_version"]:
                raise ValueError("Request closure belongs to another Environment.")
            if record["position"] <= _original(db, row)["position"]:
                raise ValueError("Request closure must follow its original record.")
            if row["state"] == "closed":
                if row["reason"] != payload["reason"]:
                    conflict = _conflict(db, row, "Request closure reason is immutable.", {"record_id": record_id})
            else:
                timestamp = finite_time(at)
                if timestamp < max(record["wall_time"], _latest_time(db, row)):
                    raise ValueError("Request closure cannot precede known request facts.")
                db.execute("UPDATE evaluation_reply_handles SET revoked_at=? WHERE system_id=? AND request_id=? AND revoked_at IS NULL",
                           (timestamp, row["system_id"], row["request_id"]))
                db.execute("UPDATE evaluation_system_requests SET state='closed',reason=?,revision=revision+1,target_json=NULL WHERE system_id=? AND request_id=?",
                           (payload["reason"], row["system_id"], row["request_id"]))
        result = _request_view(db, _get_system_request(db, record["system_id"], payload["request_id"]))
    if conflict is not None:
        raise conflict
    return result


def read_system_request(store, system_id, request_id):
    with database(store) as db:
        db.execute("BEGIN")
        return _request_view(db, _get_system_request(db, system_id, request_id))


def list_system_requests(store, connection_id, *, evaluation_run_id=None):
    """Read requests for the connection's Environment, optionally scoped to its procedure."""
    with database(store) as db:
        db.execute("BEGIN")
        connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (text(connection_id, "connection_id"),)).fetchone()
        if connection is None:
            raise ValueError("Unknown connection.")
        if evaluation_run_id is not None and connection["evaluation_run_id"] != evaluation_run_id:
            raise ValueError("Connection belongs to another Evaluation.")
        result = []
        for row in db.execute(
            "SELECT * FROM evaluation_system_requests WHERE system_id=? ORDER BY request_id", (connection["system_id"],)):
            if not _stream_visible(db, connection, _request_stream(db, row)):
                continue
            if evaluation_run_id is not None and row["target_json"] is not None:
                target = json.loads(row["target_json"])
                if _get_measurement(db, target["measurement_id"])["evaluation_run_id"] != evaluation_run_id:
                    continue
            result.append(_request_view(db, row, evaluation_run_id=evaluation_run_id))
        return result


def _current_reply_handle(db, row):
    return db.execute("SELECT * FROM evaluation_reply_handles WHERE system_id=? AND request_id=? AND revoked_at IS NULL",
                      (row["system_id"], row["request_id"])).fetchone()


def current_reply_handle(store, system_id, request_id):
    with database(store) as db:
        row = _current_reply_handle(db, _get_system_request(db, system_id, request_id))
        return None if row is None else dict(row)


def _assignment_for(db, target):
    measurement = _get_measurement(db, target["measurement_id"])
    for assignment in db.execute("""SELECT * FROM evaluation_control_assignments
                                 WHERE measurement_id=? AND source_key LIKE 'candidate:%'""",
                                 (measurement["measurement_id"],)):
        if target["decision"] in json.loads(assignment["granted_scope_json"])["decisions"]:
            return measurement, assignment
    raise ValueError("Target has no declared control assignment.")


def _assign_system_request(db, system_id, request_id, expected_revision, target, *, coordinator_id, at=None, journal_id=None):
    _integer(expected_revision, 0, "expected_revision")
    row = _get_system_request(db, system_id, request_id)
    _guard(db, coordinator_id, system_id)
    target = json_copy(target)
    journal = None
    if journal_id is not None:
        journal = _read_request(db, journal_id)
        actor = get_actor(db, journal["actor_run_id"])
        params = journal["params"]
        _shape(params, ("connection_id", "request_id", "expected_revision", "target"), label="assign_request params")
        connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (params["connection_id"],)).fetchone()
        if (journal["channel"] != "service" or journal["method"] != "assign_request" or actor["role"] != "procedure"
            or connection is None or not _stream_visible(db, connection, _request_stream(db, row))
            or connection["evaluation_run_id"] != journal["evaluation_run_id"]
            or params["request_id"] != request_id or params["expected_revision"] != expected_revision or params["target"] != target):
            raise ValueError("Assignment requires the owning procedure's exact service journal.")
        receipt = journal["progress"].get("system_request_assignment")
        if receipt is not None:
            return receipt, None
        if journal["terminal"] is not None:
            raise ValueError("A terminal assignment method without its committed receipt cannot allocate new rights.")
        run = get_run(db, journal["evaluation_run_id"])
        if actor["activity_ended_at"] is not None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
            raise ValueError("A closed procedure cannot create new reply allocations.")
        old_target = json.loads(row["target_json"]) if row["target_json"] else None
        for checked in (old_target, target):
            if checked is not None and _get_measurement(db, checked["measurement_id"])["evaluation_run_id"] != journal["evaluation_run_id"]:
                raise ValueError("A procedure can only manage its own Evaluation's reply allocations.")
    if row["revision"] != expected_revision:
        return None, _conflict(db, row, "Request allocation revision changed.", {"expected_revision": expected_revision, "target": target})
    if row["state"] != "open":
        raise ValueError("A closed request cannot be allocated.")
    if target is not None:
        _shape(target, ("measurement_id", "role", "decision"), label="ReplyTarget")
        if target not in _eligible(db, row):
            raise ValueError("ReplyTarget is not currently eligible.")
    timestamp = finite_time(at)
    if timestamp < max(_latest_time(db, row), journal["accepted_at"] if journal is not None else float('-inf')):
        raise ValueError("Allocation time cannot precede request facts.")
    old = _current_reply_handle(db, row)
    if old is not None:
        assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?", (old["assignment_id"],)).fetchone()
        if (assignment["active"] or assignment["pending_journal_id"] is not None
            or assignment["revision"] <= old["assignment_revision"] or assignment["confirmed_boundary_json"] is None):
            raise UnsupportedTransfer("Confirm revocation of the old control assignment before replacing or removing its reply handle.")
        if timestamp < json.loads(assignment["confirmed_boundary_json"])["wall_time"]:
            raise ValueError("Allocation cannot precede confirmed revocation.")
        db.execute("UPDATE evaluation_reply_handles SET revoked_at=? WHERE handle=?", (timestamp, old["handle"]))
    revision = row["revision"] + 1
    if target is not None:
        measurement, assignment = _assignment_for(db, target)
        if timestamp < max(measurement["updated_at"], json.loads(assignment["confirmed_boundary_json"])["wall_time"]):
            raise ValueError("Allocation cannot precede target admission/control facts.")
        for delivery in db.execute("SELECT envelope_blob,first_recorded_at FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound'",
                                   (assignment["actor_run_id"],)):
            payload = read_json(db, delivery["envelope_blob"])["payload"]
            if (payload["type"] == "measurement_started" and payload["measurement_id"] == measurement["measurement_id"]
                and timestamp < delivery["first_recorded_at"]):
                raise ValueError("Allocation cannot precede program measurement admission.")
        db.execute("""INSERT INTO evaluation_reply_handles
            (handle,system_id,request_id,request_revision,measurement_id,actor_run_id,decision,
             assignment_id,assignment_revision,issued_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   ("reply-" + secrets.token_urlsafe(32), system_id, request_id, revision, target["measurement_id"],
                    assignment["actor_run_id"], target["decision"], assignment["assignment_id"], assignment["revision"], timestamp))
    db.execute("UPDATE evaluation_system_requests SET revision=?,target_json=? WHERE system_id=? AND request_id=?",
               (revision, None if target is None else encode(target), system_id, request_id))
    result = _request_view(db, _get_system_request(db, system_id, request_id),
                           evaluation_run_id=journal["evaluation_run_id"] if journal is not None else None)
    if journal is not None:
        progress = {**journal["progress"], "system_request_assignment": result}
        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), journal_id))
    return result, None


def assign_system_request(store, system_id, request_id, expected_revision, target, *, coordinator_id, at=None, journal_id=None):
    with database(store) as db, transaction(db):
        result, conflict = _assign_system_request(db, system_id, request_id, expected_revision, target,
                                                coordinator_id=coordinator_id, at=at, journal_id=journal_id)
    if conflict is not None:
        raise conflict
    return result


def auto_assign_system_request(store, system_id, request_id, *, coordinator_id, evaluation_run_id=None, at=None):
    with database(store) as db, transaction(db):
        row = _get_system_request(db, system_id, request_id)
        _guard(db, coordinator_id, system_id)
        eligible = _eligible(db, row)
        if row["state"] != "open" or row["target_json"] is not None or len(eligible) != 1:
            return _request_view(db, row)
        if (evaluation_run_id is not None
                and _get_measurement(db, eligible[0]["measurement_id"])["evaluation_run_id"] != evaluation_run_id):
            return _request_view(db, row)
        result, conflict = _assign_system_request(db, system_id, request_id, row["revision"], eligible[0], coordinator_id=coordinator_id, at=at)
        if conflict:
            raise conflict
        return result


def _resolve_reply_handle(db, handle, *, actor_run_id, measurement_id, decision, operation, require_active=True):
    saved = db.execute("SELECT * FROM evaluation_reply_handles WHERE handle=?", (text(handle, "reply_handle"),)).fetchone()
    if saved is None:
        raise ReplyPermissionError("forbidden", "Unknown reply handle.")
    row = _get_system_request(db, saved["system_id"], saved["request_id"])
    if (saved["actor_run_id"] != actor_run_id or saved["measurement_id"] != measurement_id
        or saved["decision"] != decision or row["operation"] != operation):
        raise ReplyPermissionError("forbidden", "Reply handle belongs to a different actor, measurement, decision or operation.")
    target = {"measurement_id": measurement_id, "role": "candidate", "decision": decision}
    assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?", (saved["assignment_id"],)).fetchone()
    if require_active and row["state"] == "closed":
        raise ReplyPermissionError("request_closed", "The system request is closed.")
    if require_active and (saved["revoked_at"] is not None
                           or row["revision"] != saved["request_revision"]
                           or assignment["revision"] != saved["assignment_revision"]
                           or target not in _eligible(db, row)):
        raise ReplyPermissionError("reply_permission_revoked", "Reply permission is no longer active.")
    return {**dict(saved), "environment_version": row["environment_version"], "operation": row["operation"],
            "original_record_id": row["original_record_id"], "data": _original(db, row)["payload"]["data"],
            "request_state": row["state"]}


def read_reply_handle(store, handle, **ownership):
    with database(store) as db:
        db.execute("BEGIN")
        return _resolve_reply_handle(db, handle, **ownership)
