"""Durable Candidate value submissions and checked local call intent.

No function or Adapter is executed here. The trusted dispatcher supplies frozen
function observations, and must obey the Adapter's recovery and control fence
before sending the saved intent. Managed ValueBinding on_start and recorded
ProgramBinding and BackgroundProgram submissions share the same call, proof,
and effect identities. A persisted intent is not remote call acceptance.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_computations import _get_computation
from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _guard, _shape, _snapshot, _value_issues
from ._evaluation_requests import _read_request
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run, json_copy,
    put_json, read_json, record_issue, text,
)
from ._evaluation_wall_time import WallTimeAdmissionRejected, _require_time_left
from ._experiment_store import database, encode, transaction


_SUBMIT_FIELDS = ("type", "submission_id", "measurement_id", "decision", "operation", "value")


def _get_call(db, call_id):
    """Read the call with connection-derived system and Evaluation ownership."""
    row = db.execute("""SELECT c.*,m.evaluation_run_id,m.connection_id,n.system_id,n.environment_version
        FROM evaluation_calls c JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
        JOIN evaluation_connections n ON n.connection_id=m.connection_id WHERE c.call_id=?""",
                     (text(call_id, "call_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown call {call_id!r}.")
    return row


def _intent(db, call_id, *, strict=True):
    row = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND request_id=?",
                     ("call:" + call_id + ":submit",)).fetchone()
    if row is None:
        return None
    journal = _read_request(db, row["journal_id"])
    marker = journal["progress"].get("call_submission")
    if (not isinstance(marker, dict) or marker.get("call_id") != call_id
        or marker.get("adapter_journal_id") != journal["journal_id"]):
        if not strict:
            return None
        raise ValueError("Call intent is missing its protected submission receipt.")
    return journal


def _call_view(db, row):
    result = dict(row)
    result["submission"] = read_json(db, row["submission_blob"])
    if request_digest(result["submission"]) != row["submission_digest"]:
        raise ValueError("Call submission content integrity failure.")
    for field in ("principal", "state", "record_ids", "execution_ids"):
        result[field] = json.loads(result.pop(field + "_json"))
    _snapshot(result["state"])
    if result["state"]["call_id"] != row["call_id"]:
        raise ValueError("Call state identity disagrees with its saved call.")
    if row["arguments_blob"] is not None:
        result["arguments"] = read_json(db, row["arguments_blob"])
    intent = _intent(db, row["call_id"], strict=bool(result["record_ids"]))
    result["adapter_journal_id"] = None if intent is None else intent["journal_id"]
    return result


def read_call(store, call_id):
    """Read trusted ledger evidence; runtime query permissions are separate."""
    with database(store) as db:
        db.execute("BEGIN")
        return _call_view(db, _get_call(db, call_id))


def _escape(name):
    return name.replace("~", "~0").replace("/", "~1")


def _conflict(db, row, message, attempted):
    identifier = record_issue(db, "call_identity_conflict", {
        "call_id": row["call_id"], "message": message, "attempted": attempted,
    }, evaluation_run_id=row["evaluation_run_id"], system_id=row["system_id"])
    return IdentityConflict(message, issue_id=identifier)


def _snapshot_submitted(call_id):
    return {"call_id": call_id, "status": "submitted", "uncertainty": False,
            "uncertain_about": [], "result_status": "pending"}


def _reject(db, row, code, message, at, *, details=None):
    state = {"call_id": row["call_id"], "status": "rejected", "uncertainty": False,
             "uncertain_about": [], "result_status": "unavailable",
             "error": {"code": code, "message": message, "details": details}}
    db.execute("UPDATE evaluation_calls SET state_json=?,updated_at=? WHERE call_id=?", (encode(state), at, row["call_id"]))


def _definitions(db, measurement, actor):
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    interface = fixed_definition(db, task["environment_interface"], "EnvironmentInterface")["spec"]
    if actor["role"] == "background":
        name = actor["binding"]
        if (actor["managed"] or actor["measurement_id"] != measurement["measurement_id"]
                or actor["evaluation_run_id"] != measurement["evaluation_run_id"]
                or actor["participant"] != measurement["participant"] or name not in instance["background"]["programs"]
                or actor["definition_version"] != measurement["task_instance_version"]
                or actor["definition_pointer"] != "/spec/background/programs/" + _escape(name)):
            raise ValueError("BackgroundProgram does not own this measurement's declared program.")
        return instance, task, instance["background"]["programs"][name], interface
    candidate = fixed_definition(db, measurement["candidate_version"], "Candidate")["spec"]
    chosen = next(item for item in candidate["implementations"] if item["task"] == instance["task"])
    binding = chosen["bindings"][actor["binding"]]
    return instance, task, binding, interface


def _call_decision(db, row, actor, task, binding):
    """Resolve the captured submission's decision within its original binding."""
    submission = read_json(db, row["submission_blob"])
    name = submission["decision"]
    if actor["role"] == "background":
        if name != "background":
            raise ValueError("Submission decision must be background for this BackgroundProgram.")
        return name, binding["decision"]
    allowed = [binding["decision"]] if binding["kind"] == "value" else binding["decisions"]
    if name not in allowed or name not in task["decisions"]:
        raise ValueError("Call decision is outside its original Candidate binding.")
    return name, task["decisions"][name]


def _decision_location(instance, measurement, actor, name):
    if actor["role"] == "background":
        return measurement["task_instance_version"], actor["definition_pointer"] + "/decision"
    return instance["task"], "/spec/decisions/" + _escape(name)


def call_decision_definition(store, call_id):
    """Resolve the original actor-specific decision used to map and scope a call."""
    with database(store) as db:
        row = _get_call(db, call_id)
        measurement, actor = _get_measurement(db, row["measurement_id"]), get_actor(db, row["actor_run_id"])
        instance, task, binding, _ = _definitions(db, measurement, actor)
        name, decision = _call_decision(db, row, actor, task, binding)
        owner, pointer = _decision_location(instance, measurement, actor, name)
        return instance, decision, owner, pointer, _request_data(db, row)


def _request_data(db, row, *, require_active=False):
    """Return the original RequestData, retaining its wrapper around JSON null.

    Historical map/scope proofs keep the captured request after closure. Fresh
    admission/preparation separately checks the handle's current authority.
    """
    if row["request_id"] is None:
        return None
    from ._evaluation_system_requests import _resolve_reply_handle

    submission = read_json(db, row["submission_blob"])
    handle = _resolve_reply_handle(db, submission.get("reply_handle"), actor_run_id=row["actor_run_id"],
        measurement_id=row["measurement_id"], decision=submission["decision"], operation=row["operation"],
        require_active=require_active)
    if (handle["request_id"] != row["request_id"] or handle["system_id"] != row["system_id"]
        or handle["assignment_id"] != row["assignment_id"] or handle["assignment_revision"] != row["assignment_revision"]):
        raise ValueError("Call request differs from its captured reply authority.")
    return {"data": handle["data"]}


def _availability(db, row, *, at=None):
    measurement = _get_measurement(db, row["measurement_id"])
    assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?", (row["assignment_id"],)).fetchone()
    actor = get_actor(db, row["actor_run_id"])
    background = actor["role"] == "background" and not actor["managed"]
    run = get_run(db, row["evaluation_run_id"])
    if run["activity_ended_at"] is not None or run["sealed_at"] is not None:
        return "forbidden", "The Evaluation activity has ended and cannot admit new call work."
    try:
        _require_time_left(db, run["id"], [measurement["participant"]], at=at)
    except WallTimeAdmissionRejected as error:
        return "forbidden", str(error)
    active_states = ("preparing", "running") if background else ("running",)
    if (measurement["status"] not in active_states or not assignment["active"]
        or assignment["pending_journal_id"] is not None or assignment["revision"] != row["assignment_revision"]):
        return "reply_permission_revoked", "Measurement control is unavailable or its captured revision is no longer active."
    if background:
        from ._evaluation_program_messages import _has_measurement_started

        if not _has_measurement_started(db, actor["run_id"], row["measurement_id"]):
            return "forbidden", "The BackgroundProgram has not joined this measurement."
    elif measurement["context_computation_id"] is None:
        return "forbidden", "Shared Task.context has not successfully opened this binding."
    if actor["activity_ended_at"] is not None:
        return "reply_permission_revoked", "The actor has ended."
    if not background:
        candidate_run = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (actor["candidate_run_id"],)).fetchone()
        if candidate_run["close_requested_at"] is not None or candidate_run["closed_at"] is not None:
            return "reply_permission_revoked", "The Candidate binding run is closing or ended."
    connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (row["connection_id"],)).fetchone()
    if connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None:
        return "reply_permission_revoked", "The call's connection is closed or system termination is confirmed."
    if row["request_id"] is not None:
        from ._evaluation_system_requests import ReplyPermissionError

        try:
            _request_data(db, row, require_active=True)
        except ReplyPermissionError as error:
            return error.code, str(error)
    return None


def _time(db, row, at):
    measurement = _get_measurement(db, row["measurement_id"])
    actor = get_actor(db, row["actor_run_id"])
    prerequisites = [row["created_at"], row["updated_at"], measurement["updated_at"], actor["admitted_at"]]
    if actor["role"] == "candidate" and measurement["context_computation_id"] is not None:
        context = _get_computation(db, measurement["context_computation_id"])
        if context["finished_at"] is not None:
            prerequisites.append(context["finished_at"])
    if at < max(prerequisites):
        raise ValueError("Call fact time cannot precede its saved lifecycle or context prerequisites.")


def reject_unsubmitted_call(store, call_id, *, coordinator_id, at=None):
    """Settle a locally submitted call after its actual authority has closed.

    This trusted cleanup operation never dispatches or infers native failure.
    A prepared Adapter intent must keep its original reconciliation path, and
    existing terminal facts replay unchanged. The same write transaction as
    prepare_call_submission makes local rejection and intent creation exclusive.
    Temporary preparation/control uncertainty alone does not authorize cleanup.
    """
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        state = json.loads(row["state_json"])
        if state["status"] in ("succeeded", "failed", "cancelled", "rejected") or _intent(db, call_id) is not None:
            return _call_view(db, row)
        if state["status"] != "submitted" or json.loads(row["record_ids_json"]) or json.loads(row["execution_ids_json"]):
            raise ValueError("A call with physical evidence or nonlocal status requires original reconciliation.")
        if get_actor(db, row["actor_run_id"])["prepare_index"] is not None:
            from ._evaluation_preparation import _reject_closed_preparation

            return _reject_closed_preparation(db, row, timestamp)
        rejection = _availability(db, row, at=at)
        if rejection is None:
            raise ValueError("Call authority is still available; cleanup cannot reject it.")
        measurement = _get_measurement(db, row["measurement_id"])
        actor = get_actor(db, row["actor_run_id"])
        candidate = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (actor["candidate_run_id"],)).fetchone()
        run = get_run(db, row["evaluation_run_id"])
        connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (row["connection_id"],)).fetchone()
        assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?", (row["assignment_id"],)).fetchone()
        ended_times = [run["activity_ended_at"], run["sealed_at"], actor["activity_ended_at"],
                       connection["disconnected_at"], connection["termination_confirmed_at"]]
        if candidate is not None:
            ended_times.extend([candidate["close_requested_at"], candidate["closed_at"]])
        if row["request_id"] is not None:
            submission = read_json(db, row["submission_blob"])
            handle = db.execute("SELECT revoked_at FROM evaluation_reply_handles WHERE handle=? AND actor_run_id=?",
                                (submission["reply_handle"], row["actor_run_id"])).fetchone()
            if handle is not None:
                ended_times.append(handle["revoked_at"])
        confirmed = None if assignment["confirmed_boundary_json"] is None else json.loads(assignment["confirmed_boundary_json"])
        revoked = (assignment["revision"] != row["assignment_revision"] or
                   (not assignment["active"] and assignment["pending_journal_id"] is None and confirmed is not None))
        if (measurement["status"] not in ("closing", "completed", "failed", "cancelled", "unsupported")
            and not revoked and not any(value is not None for value in ended_times)):
            raise ValueError("Call authority has not closed; temporary unavailability requires reconciliation.")
        _time(db, row, timestamp)
        if any(value is not None and timestamp < value for value in ended_times) or (confirmed and timestamp < confirmed["wall_time"]):
            raise ValueError("Call cleanup time cannot precede the confirmed closure facts.")
        _reject(db, row, *rejection, timestamp)
        return _call_view(db, _get_call(db, call_id))


def admit_value_submission(store, actor_run_id, submission, *, coordinator_id, at=None):
    """Allocate raw identity before validation, with no mapping or dispatch.

    The first on_start submission consumes this managed actor/measurement cause,
    including a rejected first submission. A new ID cannot repeat that cause;
    exact identity retries always return the saved call, even after closing.
    """
    return _admit_submission(store, actor_run_id, submission, coordinator_id=coordinator_id, at=at)


def admit_program_submission(store, actor_run_id, message_id, *, coordinator_id, at=None):
    """Admit the exact output already persisted on this authenticated channel.

    Transport collection precedes this call. The inbound message is evidence;
    current measurement, binding and reply authority decide whether its new
    submission is rejected or can continue to mapping and permission checks.
    """
    from ._evaluation_program_messages import _read_program_message

    with database(store) as db:
        message = _read_program_message(db, actor_run_id, "inbound", message_id)
        submission = message["envelope"]["payload"]
    return _admit_submission(store, actor_run_id, submission, coordinator_id=coordinator_id,
                             at=at, program_message_id=message_id)


def _admit_submission(store, actor_run_id, submission, *, coordinator_id, at=None, program_message_id=None):
    submission, timestamp, conflict = json_copy(submission), finite_time(at), None
    if not isinstance(submission, dict):
        raise ValueError("Candidate submission must be an object.")
    text(submission.get("submission_id"), "submission_id")
    with database(store) as db, transaction(db):
        actor = get_actor(db, actor_run_id)
        if program_message_id is not None:
            from ._evaluation_program_messages import _read_program_message

            received = _read_program_message(db, actor_run_id, "inbound", program_message_id)
            if encode(received["envelope"]["payload"]) != encode(submission):
                raise ValueError("Program submission differs from its original channel message.")
        old = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=? AND submission_id=?",
                         (actor_run_id, submission["submission_id"])).fetchone()
        if old:
            row = _get_call(db, old["call_id"])
            if encode(read_json(db, row["submission_blob"])) != encode(submission):
                conflict = _conflict(db, row, "Actor submission identity is already bound to different raw content.", submission)
            else:
                _guard(db, coordinator_id, row["system_id"])
            result = _call_view(db, row)
        else:
            if program_message_id is not None and timestamp < received["first_recorded_at"]:
                raise ValueError("Submission admission cannot precede its recorded program message.")
            _shape(submission, _SUBMIT_FIELDS, ("reply_handle",), "CandidateOutput.submit_value")
            if submission["type"] != "submit_value":
                raise ValueError("Expected CandidateOutput type submit_value.")
            for field in ("decision", "operation"):
                if not isinstance(submission[field], str):
                    raise ValueError(f"{field} must be a string.")
            if "reply_handle" in submission:
                text(submission["reply_handle"], "reply_handle")
            measurement = _get_measurement(db, submission["measurement_id"])
            _guard(db, coordinator_id, measurement["system_id"])
            program = program_message_id is not None
            background = actor["role"] == "background" and program and not actor["managed"]
            if not background and (actor["role"] != "candidate" or bool(actor["managed"]) == program):
                raise ValueError("Submission requires an authenticated Candidate program/background or a managed ValueBinding.")
            if (actor["evaluation_run_id"] != measurement["evaluation_run_id"]
                or (not background and actor["candidate_run_id"] != measurement["candidate_run_id"])
                or actor["participant"] != measurement["participant"]):
                raise ValueError("Actor does not own this measurement's binding run.")
            source = ("background:" if background else "candidate:") + actor["binding"]
            assignment = db.execute("""SELECT * FROM evaluation_control_assignments
                WHERE measurement_id=? AND source_key=? AND actor_run_id=?""",
                (measurement["measurement_id"], source, actor_run_id)).fetchone()
            if assignment is None:
                raise ValueError("A previously admitted measurement control assignment is required.")
            instance, task, binding, interface = _definitions(db, measurement, actor)
            request_id, captured_revision, handle_rejection = None, assignment["revision"], None
            if background and "reply_handle" in submission:
                handle_rejection = ("unsupported", "This BackgroundProgram runtime supports proactive calls only.")
            elif program and "reply_handle" in submission:
                from ._evaluation_system_requests import ReplyPermissionError, _resolve_reply_handle

                try:
                    handle = _resolve_reply_handle(db, submission["reply_handle"], actor_run_id=actor_run_id,
                        measurement_id=measurement["measurement_id"], decision=submission["decision"],
                        operation=submission["operation"], require_active=False)
                    request_id, captured_revision = handle["request_id"], handle["assignment_revision"]
                    if handle["assignment_id"] != assignment["assignment_id"] or handle["system_id"] != measurement["system_id"]:
                        raise ValueError("Reply handle differs from the actor's recorded control assignment.")
                except ReplyPermissionError as error:
                    handle_rejection = (error.code, str(error))
            principal = {"role": actor["role"], "run_id": actor_run_id, "participant": actor["participant"],
                         "measurement_id": measurement["measurement_id"]}
            if not background:
                principal["binding"] = actor["binding"]
            call_id = "call-" + uuid4().hex
            db.execute("""INSERT INTO evaluation_calls
                (call_id,actor_run_id,submission_id,submission_blob,submission_digest,measurement_id,assignment_id,
                 assignment_revision,operation,request_id,principal_json,state_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (call_id, actor_run_id, submission["submission_id"],
                    put_json(db, submission), request_digest(submission), measurement["measurement_id"], assignment["assignment_id"],
                    captured_revision, submission["operation"], request_id, encode(principal), encode(_snapshot_submitted(call_id)), timestamp, timestamp))
            row = _get_call(db, call_id)
            _time(db, row, timestamp)
            rejection = _availability(db, row, at=at)
            previous = None if program else db.execute(
                "SELECT call_id FROM evaluation_calls WHERE actor_run_id=? AND measurement_id=? AND call_id<>? LIMIT 1",
                (actor_run_id, measurement["measurement_id"], call_id)).fetchone()
            if program:
                from ._evaluation_program_messages import _has_measurement_started

                if handle_rejection:
                    rejection = handle_rejection
                elif not _has_measurement_started(db, actor_run_id, measurement["measurement_id"]):
                    rejection = ("forbidden", "This program has not joined the measurement.")
                elif background and received["first_recorded_at"] < db.execute(
                        """SELECT first_recorded_at FROM evaluation_program_messages
                           WHERE actor_run_id=? AND direction='outbound' AND message_id=?""",
                        (actor_run_id, "background-started:" + measurement["measurement_id"])).fetchone()[0]:
                    rejection = ("forbidden", "Background submission arrived before its program joined the measurement.")
                elif background and submission["decision"] != "background":
                    rejection = ("forbidden", "Submission decision must be background for this BackgroundProgram.")
                elif not background and (binding["kind"] != "program" or submission["decision"] not in binding["decisions"]):
                    rejection = ("forbidden", "Submission decision is outside this ProgramBinding.")
                else:
                    decision = binding["decision"] if background else task["decisions"][submission["decision"]]
                    operation = interface["operations"].get(submission["operation"])
                    mode = "on_request" if "reply_handle" in submission else "proactive"
                    if (submission["operation"] not in decision["operations"] or decision["call_mode"] not in (mode, "both")
                        or operation is None or operation["call_mode"] not in (mode, "both")):
                        rejection = ("forbidden", "Operation is outside this binding's Task/interface invocation scope.")
                    else:
                        issues = _value_issues(submission["value"], decision["value_schema"], "Decision.value_schema")
                        if issues:
                            rejection = ("invalid_arguments", issues[0]["message"])
            elif previous:
                rejection = ("forbidden", "This managed on_start cause already has a persisted submission; reuse its original identity.")
            elif binding["kind"] != "value" or binding["invoke"]["when"] != "on_start" or "reply_handle" in submission:
                rejection = ("unsupported", "Only managed on_start proactive submissions are supported; reply/request routing is not implemented.")
            elif submission["decision"] != binding["decision"] or submission["operation"] != binding["invoke"]["operation"]:
                rejection = ("forbidden", "Submission decision/operation differs from this fixed ValueBinding invocation.")
            elif encode(submission["value"]) != encode(binding["value"]):
                rejection = ("invalid_arguments", "Submission value differs from this fixed ValueBinding value.")
            else:
                decision = task["decisions"][binding["decision"]]
                operation = interface["operations"].get(submission["operation"])
                if (submission["operation"] not in decision["operations"] or decision["call_mode"] not in ("proactive", "both")
                    or operation is None or operation["call_mode"] not in ("proactive", "both")):
                    rejection = ("forbidden", "Operation is outside the binding's proactive Task/interface scope.")
                else:
                    issues = _value_issues(submission["value"], decision["value_schema"], "Decision.value_schema")
                    if issues:
                        rejection = ("invalid_arguments", issues[0]["message"])
            if rejection:
                _reject(db, row, *rejection, timestamp)
            result = _call_view(db, _get_call(db, call_id))
    if conflict:
        raise conflict
    return result


def _proof(db, row, identity, *, step, owner, pointer, expected, at):
    computation = _get_computation(db, identity)
    if (computation["evaluation_run_id"] != row["evaluation_run_id"] or computation["owner_version"] != owner
        or computation["function_pointer"] != pointer or computation["purpose"] != "call_" + step
        or computation["cause_key"] != "call:" + row["call_id"] + ":" + step
        or encode(read_json(db, computation["input_blob"])) != encode(expected)):
        raise ValueError("Call computation does not match its fixed cause, owner, function and exact input.")
    if computation["finished_at"] is None:
        raise ValueError("Call computation is not finished; preserve the pending call.")
    if computation["finished_at"] < row["created_at"] or at < computation["finished_at"]:
        raise ValueError("Call computation timestamps must follow submission and precede use.")
    return computation


def bind_call_arguments(store, call_id, *, map_computation_id=None, coordinator_id, at=None):
    """Bind actual arguments once; a map failure preserves the rejected raw call."""
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        state = json.loads(row["state_json"])
        if state["status"] in ("rejected", "cancelled", "failed", "succeeded"):
            return _call_view(db, row)
        measurement = _get_measurement(db, row["measurement_id"])
        actor = get_actor(db, row["actor_run_id"])
        instance, task, binding, interface = _definitions(db, measurement, actor)
        submission = read_json(db, row["submission_blob"])
        decision_name, decision = _call_decision(db, row, actor, task, binding)
        owner, pointer = _decision_location(instance, measurement, actor, decision_name)
        proof = None
        if "map" in decision:
            proof = _proof(db, row, map_computation_id, step="map", owner=owner,
                pointer=pointer + "/map",
                expected={"operation": row["operation"], "value": submission["value"], "request": _request_data(db, row),
                          "parameters": instance["parameters"]},
                at=timestamp if row["arguments_blob"] is None else row["updated_at"])
            if proof["error_json"] is not None:
                if row["arguments_blob"] is not None:
                    conflict = _conflict(db, row, "Mapped arguments are already fixed by another outcome.", {"map_computation_id": map_computation_id})
                else:
                    _time(db, row, timestamp)
                    _reject(db, row, "protocol_error", "Decision.map failed; no Adapter submission was created.", timestamp,
                            details={"map_computation_id": map_computation_id})
                arguments = None
            else:
                arguments = read_json(db, proof["output_blob"])
        else:
            if map_computation_id is not None:
                raise ValueError("This Decision has no map function.")
            arguments = submission["value"]
        if proof is None or proof["error_json"] is None:
            if row["arguments_blob"] is not None:
                if encode(read_json(db, row["arguments_blob"])) != encode(arguments):
                    conflict = _conflict(db, row, "Call arguments are already fixed.", {"arguments": arguments})
            else:
                _time(db, row, timestamp)
                rejection = _availability(db, row, at=at)
                if rejection:
                    _reject(db, row, *rejection, timestamp)
                else:
                    db.execute("UPDATE evaluation_calls SET arguments_blob=?,updated_at=? WHERE call_id=?",
                               (put_json(db, arguments), timestamp, call_id))
                    issues = _value_issues(arguments, interface["operations"][row["operation"]]["arguments_schema"], "operation arguments_schema")
                    if issues:
                        _reject(db, row, "invalid_arguments", issues[0]["message"], timestamp)
        result = _call_view(db, _get_call(db, call_id))
    if conflict:
        raise conflict
    return result


def _permission_result(db, proof):
    return proof["error_json"] is None and read_json(db, proof["output_blob"]) is True


def _save_adapter_intent(db, row, arguments, sender_id, coordinator_id, system_time, timestamp,
                         *, map_identity=None, scope_computation_id=None, permissions_computation_id=None):
    from ._evaluation_records import _append_local_message
    from ._evaluation_requests import _accept_request

    conflict = None
    call_id = row["call_id"]
    stream = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender_id,)).fetchone()
    if stream is None or stream["system_id"] != row["system_id"] or stream["environment_version"] != row["environment_version"]:
        raise ValueError("Outgoing Core sender must be registered for this call's Environment/system.")
    envelope = {"message_id": "message-" + uuid4().hex, "sender_id": sender_id, "system_id": row["system_id"],
                "sequence": stream["last_processed_sequence"] + 1, "system_time": system_time,
                "payload": {"type": "call", "call_id": call_id, "operation": row["operation"], "arguments": arguments}}
    if row["request_id"] is not None:
        envelope["payload"]["request_id"] = row["request_id"]
    db.execute("SAVEPOINT call_intent")
    try:
        record = _append_local_message(db, row["connection_id"], envelope,
                                       coordinator_id=coordinator_id, at=timestamp)
        params = {"connection_id": row["connection_id"], "assignment_id": row["assignment_id"],
                  "revision": row["assignment_revision"], "message": envelope}
        journal, journal_conflict = _accept_request(db, channel="adapter", scope_id="",
            request_id="call:" + call_id + ":submit", method="submit_call", params=params,
            actor_run_id=row["actor_run_id"], evaluation_run_id=row["evaluation_run_id"],
            environment_version=row["environment_version"], connection_id=row["connection_id"], at=timestamp)
        if journal_conflict:
            raise IdentityConflict(str(journal_conflict))
        marker = {"call_id": call_id, "adapter_journal_id": journal["journal_id"], "record_id": record["record_id"],
                  "message": envelope, "arguments_blob": row["arguments_blob"], "map_computation_id": map_identity,
                  "scope_computation_id": scope_computation_id, "permissions_computation_id": permissions_computation_id}
        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                   (encode({**journal["progress"], "call_submission": marker}), journal["journal_id"]))
        records = [*json.loads(row["record_ids_json"]), record["record_id"]]
        db.execute("UPDATE evaluation_calls SET record_ids_json=?,updated_at=? WHERE call_id=?",
                   (encode(records), timestamp, call_id))
    except IdentityConflict as error:
        db.execute("ROLLBACK TO call_intent")
        db.execute("RELEASE call_intent")
        conflict = _conflict(db, row, str(error), {"call_id": call_id, "sender_id": sender_id})
    else:
        db.execute("RELEASE call_intent")
    return conflict


def prepare_call_submission(
    store, call_id, *, scope_computation_id, permissions_computation_id=None,
    coordinator_id, sender_id, system_time=None, at=None,
):
    """Freeze checked outgoing intent, its local record and journal atomically.

    The sender must be the runtime's separately registered actual Core stream,
    never an Adapter's outbox. The saved call message proves local submission
    intent; only subsequent Adapter evidence can establish acceptance/execution.
    """
    timestamp, conflict = finite_time(at), None
    sender_id = text(sender_id, "sender_id")
    system_time = json_copy(system_time)
    if system_time is not None:
        finite_time(system_time)
    with database(store) as db, transaction(db):
        row = _get_call(db, call_id)
        _guard(db, coordinator_id, row["system_id"])
        try:
            existing = _intent(db, call_id)
        except ValueError as error:
            conflict = _conflict(db, row, "The stable Adapter request identity is occupied without this call's submission receipt: " + str(error),
                                 {"request_id": "call:" + call_id + ":submit"})
            existing = None
        if conflict:
            result = None
        elif existing is not None:
            marker = existing["progress"]["call_submission"]
            if (marker["scope_computation_id"] != scope_computation_id
                or marker["permissions_computation_id"] != permissions_computation_id
                or marker["message"]["sender_id"] != sender_id
                or encode(marker["message"]["system_time"]) != encode(system_time)):
                conflict = _conflict(db, row, "Call submission intent and proof identities are already fixed.", {
                    "scope_computation_id": scope_computation_id, "permissions_computation_id": permissions_computation_id,
                    "sender_id": sender_id, "system_time": system_time,
                })
            result = _call_view(db, row)
        elif json.loads(row["state_json"])["status"] in ("rejected", "cancelled", "failed", "succeeded"):
            result = _call_view(db, row)
        else:
            _time(db, row, timestamp)
            rejection = _availability(db, row, at=at)
            if rejection:
                _reject(db, row, *rejection, timestamp)
            else:
                if row["arguments_blob"] is None:
                    raise ValueError("Call arguments must be bound before preparing Adapter intent.")
                actor = get_actor(db, row["actor_run_id"])
                measurement = _get_measurement(db, row["measurement_id"])
                instance, task, binding, _ = _definitions(db, measurement, actor)
                submission = read_json(db, row["submission_blob"])
                arguments = read_json(db, row["arguments_blob"])
                decision_name, decision = _call_decision(db, row, actor, task, binding)
                owner, pointer = _decision_location(instance, measurement, actor, decision_name)
                map_identity = None
                if "map" in decision:
                    mapped = db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                                        (row["evaluation_run_id"], "call:" + call_id + ":map")).fetchone()
                    if mapped is None:
                        raise ValueError("Mapped arguments require their original completed map computation.")
                    map_identity = mapped["computation_id"]
                    proof = _proof(db, row, map_identity, step="map", owner=owner, pointer=pointer + "/map",
                        expected={"operation": row["operation"], "value": submission["value"], "request": _request_data(db, row),
                                  "parameters": instance["parameters"]}, at=timestamp)
                    if proof["error_json"] is not None or encode(read_json(db, proof["output_blob"])) != encode(arguments):
                        raise ValueError("Bound call arguments disagree with their frozen map result.")
                elif encode(arguments) != encode(submission["value"]):
                    raise ValueError("No-map call arguments must equal the original submitted value.")
                scope = _proof(db, row, scope_computation_id, step="scope", owner=owner, pointer=pointer + "/arguments_scope",
                    expected={"operation": row["operation"], "arguments": arguments, "request": _request_data(db, row),
                              "parameters": instance["parameters"]}, at=timestamp)
                if not _permission_result(db, scope):
                    _reject(db, row, "forbidden", "Task arguments_scope did not confirm true; no Adapter intent was created.", timestamp,
                            details={"scope_computation_id": scope_computation_id})
                else:
                    run = get_run(db, row["evaluation_run_id"])
                    permission = _proof(db, row, permissions_computation_id, step="permissions", owner=run["evaluation_version"],
                        pointer="/spec/permissions", expected={"principal": json.loads(row["principal_json"]), "service": "submit_value",
                            "arguments": {key: value for key, value in submission.items() if key != "type"}}, at=timestamp)
                    if not _permission_result(db, permission):
                        _reject(db, row, "forbidden", "Evaluation.permissions did not confirm true; no Adapter intent was created.", timestamp,
                                details={"permissions_computation_id": permissions_computation_id})
                    else:
                        conflict = _save_adapter_intent(db, row, arguments, sender_id, coordinator_id, system_time, timestamp,
                                                        map_identity=map_identity, scope_computation_id=scope_computation_id,
                                                        permissions_computation_id=permissions_computation_id)
            result = None if conflict else _call_view(db, _get_call(db, call_id))
    if conflict:
        raise conflict
    return result
