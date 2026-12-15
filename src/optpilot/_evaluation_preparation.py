"""Ledger ownership and fixed permissions for Task Instance preparation calls."""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_calls import (
    _call_view, _get_call, _intent, _permission_result, _proof, _reject, _save_adapter_intent, _snapshot_submitted, _time,
)
from ._evaluation_measurements import _assignment, _get_measurement, _task
from ._evaluation_records import _guard, _value_issues
from ._evaluation_store import finite_time, fixed_definition, get_actor, get_run, put_json, read_json, text
from ._experiment_store import database, encode, transaction
from .function_runtime import _input_refs


def _allocate_preparations(db, measurement, declarations, control, timestamp):
    for index, declaration in enumerate(declarations):
        actor, key = "prepare-" + uuid4().hex, f"prepare:{index}"
        db.execute("""INSERT INTO evaluation_actors
            (run_id,evaluation_run_id,role,managed,participant,measurement_id,prepare_index,
             definition_version,definition_pointer,resolution_json,admitted_at)
            VALUES (?,?,'background',1,?,?,?,?,?,'{}',?)""",
            (actor, measurement["evaluation_run_id"], measurement["participant"], measurement["measurement_id"], index,
             measurement["task_instance_version"], f"/spec/background/prepare/{index}", timestamp))
        db.execute("""INSERT INTO evaluation_control_assignments
            (assignment_id,measurement_id,source_key,actor_run_id,active,control_blob,granted_scope_json)
            VALUES (?,?,?,?,0,?,?)""", ("assignment-" + uuid4().hex, measurement["measurement_id"], key, actor,
                                         put_json(db, control.get(key)), encode(declaration)))


def _definitions(db, actor, measurement):
    instance, task = _task(db, measurement)
    index = actor["prepare_index"]
    declarations = instance["background"]["prepare"]
    if (actor["role"] != "background" or not actor["managed"] or type(index) is not int or not 0 <= index < len(declarations)
        or actor["definition_version"] != measurement["task_instance_version"] or actor["measurement_id"] != measurement["measurement_id"]
        or actor["participant"] != measurement["participant"] or actor["definition_pointer"] != f"/spec/background/prepare/{index}"):
        raise ValueError("Preparation requires the fixed managed source for this measurement.")
    interface = fixed_definition(db, task["environment_interface"], "EnvironmentInterface")["spec"]
    return declarations[index], interface


def _submission(actor, measurement, declaration):
    return {"type": "prepare_call", "submission_id": "preparation:" + actor["run_id"],
            "measurement_id": measurement["measurement_id"], "prepare_index": actor["prepare_index"], **declaration}


def preparation_permission_input(call):
    return {"principal": call["principal"], "service": "prepare_call",
            "arguments": {"operation": call["operation"], "arguments": call["arguments"]}}


def _principal(actor, measurement):
    return {"role": "background", "run_id": actor["run_id"], "participant": actor["participant"],
            "measurement_id": measurement["measurement_id"], "prepare_index": actor["prepare_index"]}


def _validate_call(db, row):
    actor = get_actor(db, row["actor_run_id"])
    measurement = _get_measurement(db, row["measurement_id"])
    declaration, _ = _definitions(db, actor, measurement)
    assignment = _assignment(db, row["assignment_id"])
    if (assignment["actor_run_id"] != actor["run_id"] or assignment["measurement_id"] != measurement["measurement_id"]
            or assignment["source_key"] != f"prepare:{actor['prepare_index']}"
            or assignment["granted_scope_json"] != encode(declaration)
            or encode(read_json(db, row["submission_blob"])) != encode(_submission(actor, measurement, declaration))
            or encode(read_json(db, row["arguments_blob"])) != encode(declaration["arguments"])
            or row["operation"] != declaration["operation"] or row["request_id"] is not None
            or row["principal_json"] != encode(_principal(actor, measurement))):
        raise ValueError("The preparation call differs from its fixed source declaration.")
    return actor, measurement, declaration


def _successful(state):
    return state["status"] == "succeeded" and not state["uncertainty"] and not state["uncertain_about"]


def _require_preparations(db, measurement, *, before_index=None):
    """Verify every preceding preparation completed and released its control."""
    instance, _ = _task(db, measurement)
    count = len(instance["background"]["prepare"]) if before_index is None else before_index
    if count == 0:
        return
    rows = db.execute("""SELECT a.prepare_index,a.activity_ended_at,x.source_key,x.active,x.pending_journal_id,
               x.confirmed_boundary_json,x.revision,c.assignment_revision,c.state_json
        FROM evaluation_actors a JOIN evaluation_control_assignments x ON a.run_id=x.actor_run_id
        LEFT JOIN evaluation_calls c ON a.run_id=c.actor_run_id
        WHERE a.measurement_id=? AND a.prepare_index<? ORDER BY a.prepare_index""", (measurement["measurement_id"], count)).fetchall()
    if (len(rows) != count or [row["prepare_index"] for row in rows] != list(range(count))
            or any(row["source_key"] != f"prepare:{row['prepare_index']}" or row["activity_ended_at"] is None
                   or row["active"] or row["pending_journal_id"] is not None or row["confirmed_boundary_json"] is None
                   or row["state_json"] is None or row["revision"] <= row["assignment_revision"]
                   or not _successful(json.loads(row["state_json"])) for row in rows)):
        raise ValueError("Prior preparation calls must succeed and release control before proceeding.")


def admit_preparation_call(store, measurement_id, index, *, coordinator_id, at=None):
    """Allocate the one local call for a fixed preparation source."""
    if type(index) is not int or index < 0:
        raise ValueError("Preparation index must be a nonnegative integer.")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE measurement_id=? AND source_key=?",
                                (measurement_id, f"prepare:{index}")).fetchone()
        if assignment is None:
            raise ValueError("No such preparation source is assigned to this measurement.")
        actor = get_actor(db, assignment["actor_run_id"])
        declaration, interface = _definitions(db, actor, measurement)
        existing = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (actor["run_id"],)).fetchone()
        if existing is not None:
            row = _get_call(db, existing["call_id"])
            _validate_call(db, row)
            return _call_view(db, row)
        run = get_run(db, measurement["evaluation_run_id"])
        if measurement["status"] != "preparing" or actor["activity_ended_at"] is not None or run["activity_ended_at"] is not None:
            raise ValueError("A new preparation call requires an active preparing measurement.")
        _require_preparations(db, measurement, before_index=index)
        if timestamp < max(measurement["updated_at"], actor["admitted_at"]):
            raise ValueError("Preparation call cannot precede its admitted source.")
        submission, call_id = _submission(actor, measurement, declaration), "call-" + uuid4().hex
        db.execute("""INSERT INTO evaluation_calls
            (call_id,actor_run_id,submission_id,submission_blob,submission_digest,measurement_id,assignment_id,
             assignment_revision,operation,principal_json,arguments_blob,state_json,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (call_id, actor["run_id"], submission["submission_id"], put_json(db, submission),
                request_digest(submission), measurement_id, assignment["assignment_id"], assignment["revision"], declaration["operation"],
                encode(_principal(actor, measurement)), put_json(db, declaration["arguments"]), encode(_snapshot_submitted(call_id)), timestamp, timestamp))
        row = _get_call(db, call_id)
        operation = interface["operations"].get(row["operation"])
        if operation is None or operation["call_mode"] not in ("proactive", "both"):
            _reject(db, row, "forbidden", "Preparation operation is outside the fixed proactive interface.", timestamp)
        elif _input_refs(declaration["arguments"]):
            _reject(db, row, "unsupported", "This preparation adapter cannot grant call-specific access to argument resources.", timestamp)
        else:
            issues = _value_issues(declaration["arguments"], operation["arguments_schema"], "preparation arguments_schema")
            if issues:
                _reject(db, row, "invalid_arguments", issues[0]["message"], timestamp)
        return _call_view(db, _get_call(db, call_id))


def _permission_proof(db, row, identity, timestamp):
    _validate_call(db, row)
    owner = get_run(db, row["evaluation_run_id"])["evaluation_version"]
    return _proof(db, row, identity, step="prepare_permissions", owner=owner, pointer="/spec/permissions",
                  expected=preparation_permission_input(_call_view(db, row)), at=timestamp)


def _permission_measurements(db, computation, value):
    cause = computation["cause_key"]
    prefix, suffix = "call:", ":prepare_permissions"
    if not cause.startswith(prefix) or not cause.endswith(suffix):
        raise ValueError("Preparation permission is missing its original call cause.")
    row = _get_call(db, cause[len(prefix):-len(suffix)])
    _validate_call(db, row)
    if (computation["evaluation_run_id"] != row["evaluation_run_id"]
            or computation["owner_version"] != get_run(db, row["evaluation_run_id"])["evaluation_version"]
            or computation["function_pointer"] != "/spec/permissions" or computation["cause_journal_id"] is not None
            or encode(value) != encode(preparation_permission_input(_call_view(db, row)))):
        raise ValueError("Preparation permission must match the frozen source and exact arguments.")
    return [row["measurement_id"]]


def _require_control_permission(db, measurement, assignment):
    actor = get_actor(db, assignment["actor_run_id"])
    _definitions(db, actor, measurement)
    if measurement["status"] != "preparing" or actor["activity_ended_at"] is not None:
        raise ValueError("Preparation control is only available to the active preparing source.")
    call = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (actor["run_id"],)).fetchone()
    if call is None:
        raise ValueError("Preparation control requires its original admitted call.")
    row = _get_call(db, call["call_id"])
    proof = db.execute("SELECT computation_id,finished_at FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                       (row["evaluation_run_id"], "call:" + row["call_id"] + ":prepare_permissions")).fetchone()
    if (proof is None or proof["finished_at"] is None or json.loads(row["state_json"])["status"] != "submitted"
            or not _permission_result(db, _permission_proof(db, row, proof["computation_id"], proof["finished_at"]))):
        raise ValueError("Preparation control requires true from its original permissions computation.")


def check_preparation_permission(store, call_id, computation_id, *, coordinator_id, at=None):
    """Persist a real denial before the coordinator attempts control acquisition."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        proof = _permission_proof(db, row, computation_id, timestamp)
        if not _permission_result(db, proof) and json.loads(row["state_json"])["status"] == "submitted":
            _time(db, row, timestamp)
            _reject(db, row, "forbidden", "Preparation permissions did not confirm true.", timestamp,
                    details={"permissions_computation_id": computation_id})
        return _call_view(db, _get_call(db, call_id))


def reject_unresolved_preparation_permission(store, call_id, message, *, coordinator_id, at=None):
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        _validate_call(db, row)
        if json.loads(row["state_json"])["status"] == "submitted" and _intent(db, call_id) is None:
            _time(db, row, timestamp)
            _reject(db, row, "forbidden", "Preparation permission could not be resolved.", timestamp, details=str(message))
        return _call_view(db, _get_call(db, call_id))


def prepare_preparation_intent(store, call_id, computation_id, *, coordinator_id, sender_id, at=None):
    """Freeze one Adapter intent after both permission and the original control claim."""
    timestamp, conflict = finite_time(at), None
    sender_id = text(sender_id, "sender_id")
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        actor, measurement, declaration = _validate_call(db, row)
        proof = _permission_proof(db, row, computation_id, timestamp)
        intent = _intent(db, call_id)
        if intent is not None:
            marker = intent["progress"]["call_submission"]
            if marker["permissions_computation_id"] != computation_id or marker["message"]["sender_id"] != sender_id:
                raise ValueError("Preparation intent already has a different permission or sender.")
        else:
            _time(db, row, timestamp)
            assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?", (row["assignment_id"],)).fetchone()
            connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (row["connection_id"],)).fetchone()
            run = get_run(db, row["evaluation_run_id"])
            if (measurement["status"] != "preparing" or actor["activity_ended_at"] is not None
                or run["activity_ended_at"] is not None or connection["disconnected_at"] is not None
                or connection["termination_confirmed_at"] is not None or json.loads(row["state_json"])["status"] != "submitted"
                or not _permission_result(db, proof) or not assignment["active"] or assignment["pending_journal_id"] is not None
                or assignment["confirmed_boundary_json"] is None):
                raise ValueError("Preparation intent requires the active measurement, exact grant and confirmed control.")
            boundary = json.loads(assignment["confirmed_boundary_json"])
            if timestamp < boundary["wall_time"]:
                raise ValueError("Preparation intent cannot precede confirmed control.")
            db.execute("SAVEPOINT preparation_revision")
            db.execute("UPDATE evaluation_calls SET assignment_revision=? WHERE call_id=?", (assignment["revision"], call_id))
            row = _get_call(db, call_id)
            conflict = _save_adapter_intent(db, row, declaration["arguments"], sender_id, coordinator_id, None, timestamp,
                                            permissions_computation_id=computation_id)
            if conflict:
                evidence = {"call_id": call_id, "sender_id": sender_id}
                db.execute("ROLLBACK TO preparation_revision")
                from ._evaluation_calls import _conflict
                conflict = _conflict(db, row, str(conflict), evidence)
            db.execute("RELEASE preparation_revision")
        result = _call_view(db, _get_call(db, call_id))
    if conflict:
        raise conflict
    return result


def finish_preparation_source(store, call_id, *, coordinator_id, at=None):
    """End a successful source after confirmed control release."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        actor, _, _ = _validate_call(db, row)
        if actor["activity_ended_at"] is None:
            assignment = _assignment(db, row["assignment_id"])
            intent = _intent(db, call_id)
            if (intent is None or intent["terminal"] is None or intent["terminal"]["outcome"] != "ok"
                    or not _successful(json.loads(row["state_json"])) or assignment["active"]
                    or assignment["pending_journal_id"] is not None or assignment["confirmed_boundary_json"] is None
                    or assignment["revision"] <= row["assignment_revision"]):
                raise ValueError("Preparation source must confirm call success and release control before ending.")
            boundary = json.loads(assignment["confirmed_boundary_json"])
            _time(db, row, timestamp)
            if timestamp < boundary["wall_time"]:
                raise ValueError("Preparation end cannot precede confirmed control release.")
            db.execute("UPDATE evaluation_actors SET activity_ended_at=? WHERE run_id=?", (timestamp, actor["run_id"]))


def _close_preparations(db, measurement, timestamp):
    """End managed sources at measurement close and settle calls never dispatched."""
    rows = db.execute("SELECT run_id FROM evaluation_actors WHERE measurement_id=? AND prepare_index IS NOT NULL AND activity_ended_at IS NULL",
                      (measurement["measurement_id"],)).fetchall()
    pending = db.execute("""SELECT 1 FROM evaluation_computations c JOIN evaluation_calls a
        ON c.cause_key='call:'||a.call_id||':prepare_permissions'
        WHERE c.evaluation_run_id=? AND c.purpose='call_prepare_permissions' AND a.measurement_id=?
        AND c.finished_at IS NULL LIMIT 1""", (measurement["evaluation_run_id"], measurement["measurement_id"])).fetchone()
    if pending is not None:
        raise ValueError("Preparation permission is unresolved; measurement remains closing.")
    for actor in rows:
        call = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (actor["run_id"],)).fetchone()
        if call is not None:
            row = _get_call(db, call["call_id"])
            if json.loads(row["state_json"])["status"] == "submitted" and _intent(db, row["call_id"]) is None:
                _reject(db, row, "reply_permission_revoked", "Measurement closed before Adapter intent was admitted.", timestamp)
        db.execute("UPDATE evaluation_actors SET activity_ended_at=? WHERE run_id=?", (timestamp, actor["run_id"]))


def _reject_closed_preparation(db, row, timestamp):
    _, measurement, _ = _validate_call(db, row)
    if measurement["status"] not in ("closing", "completed", "failed", "cancelled", "unsupported"):
        raise ValueError("Preparation call authority has not closed.")
    _time(db, row, timestamp)
    _reject(db, row, "reply_permission_revoked", "Measurement closed before Adapter intent was admitted.", timestamp)
    return _call_view(db, _get_call(db, row["call_id"]))
