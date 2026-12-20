"""Trusted local-coordinator measurement facts and control reconciliation.

This ledger does not run preparation, permissions, context, or Adapter methods.
A dispatcher must enforce Evaluation.permissions before invoking these internal
APIs. Persisted Task scope is an upper bound, not authorization to bypass those
checks. Start, successful context, and confirmed revocation are distinct facts.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_records import _boundary, _guard, _require_value, _shape
from ._evaluation_requests import _read_request, _reconcile_request
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run, json_copy,
    put_json, read_json, record_issue, text,
)
from ._evaluation_wall_time import WallTimeAdmissionRejected, _hard_deadline, _require_time_left
from ._experiment_store import database, encode, transaction


_TERMINAL = ("completed", "failed", "cancelled", "unsupported")
_REASONS = {"task_stop": "completed", "procedure": "completed", "system_end": "completed",
            "failed": "failed", "cancelled": "cancelled", "budget": "cancelled", "safety": "cancelled",
            "unsupported": "unsupported"}


class MeasurementRejected(ValueError):
    """The requested measurement is outside its recorded authorization."""


class MeasurementSubmissionConflict(IdentityConflict):
    """Another owner or request already holds this measurement submission ID."""

    @property
    def result(self):
        return {"outcome": "rejected", "error": {"code": "identity_conflict", "message": str(self), "details": None}}


def _get_measurement(db, measurement_id, *, summary=False):
    """Read a measurement with immutable connection-derived owner bindings."""
    columns = ("m.measurement_id, m.evaluation_run_id, c.environment_version, m.status, m.start_json, m.end_json"
               if summary else "m.*, c.system_id, c.environment_version")
    row = db.execute(f"""SELECT {columns} FROM evaluation_measurements m
                        JOIN evaluation_connections c ON c.connection_id=m.connection_id
                        WHERE m.measurement_id=?""", (text(measurement_id, "measurement_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown measurement {measurement_id!r}.")
    return row


def _assignment_view(db, row):
    result = dict(row)
    result["active"] = bool(result["active"])
    result["control"] = read_json(db, result.pop("control_blob"))
    result["granted_scope"] = json.loads(result.pop("granted_scope_json"))
    raw = result.pop("confirmed_boundary_json")
    result["confirmed_boundary"] = None if raw is None else json.loads(raw)
    return result


def _execution_use_rows(db, measurement_id, *, execution_id=None):
    if execution_id is not None:
        # Without the explicit index, SQLite can choose the ordered primary
        # key and inspect every other execution in the measurement.
        return db.execute("""SELECT ordinal,use_json FROM evaluation_execution_uses
            INDEXED BY evaluation_execution_uses_by_execution WHERE measurement_id=? AND execution_id=?
            ORDER BY ordinal""", (measurement_id, execution_id))
    return db.execute("""SELECT ordinal,use_json FROM evaluation_execution_uses WHERE measurement_id=?
        ORDER BY ordinal""", (measurement_id,))


def _measurement_view(db, row, *, include_execution_use=True):
    result = dict(row)
    result["submission"] = read_json(db, result.pop("submission_blob"))
    if request_digest(result["submission"]) != result["submission_digest"]:
        raise ValueError("Measurement submission content integrity failure.")
    # Global submissions already store the public ID. Their frozen evidence
    # need not include a request envelope. Only procedure-local keys need decoding.
    run = get_run(db, result["evaluation_run_id"])
    resolution = json.loads(run["resolution_json"])
    if resolution.get("measurement_submission_scope") == "procedure-v1":
        submission = result["submission"]
        request = submission.get("request") if isinstance(submission, dict) else None
        if (not isinstance(request, dict) or submission.get("actor_run_id") != run["procedure_run_id"]
                or submission.get("evaluation_run_id") != run["id"]
                or measurement_submission_key(resolution, run["procedure_run_id"],
                                              text(request.get("submission_id"), "submission_id")) != result["submission_id"]):
            raise ValueError("Measurement submission identity integrity failure.")
        result["submission_id"] = request["submission_id"]
    for field in ("start", "end", "condition_records", "record_ids", "issues"):
        raw = result.pop(field + "_json")
        result[field] = None if raw is None else json.loads(raw)
    result.pop("execution_use_json")
    if include_execution_use:
        result["execution_use"] = [json.loads(use["use_json"]) for use in _execution_use_rows(db, row["measurement_id"])]
    result["task_instance"] = result["task_instance_version"]
    result["candidate"] = result["candidate_version"]
    result["environment"] = result["environment_version"]
    result["assignments"] = [_assignment_view(db, item) for item in db.execute(
        "SELECT * FROM evaluation_control_assignments WHERE measurement_id=? ORDER BY source_key",
        (row["measurement_id"],),
    )]
    return result


def read_measurement(store, measurement_id, *, include_execution_use=True):
    """Read trusted author evidence, without applying a runtime program policy."""
    with database(store) as db:
        db.execute("BEGIN")
        return _measurement_view(db, _get_measurement(db, measurement_id), include_execution_use=include_execution_use)


def read_measurement_summary(store, measurement_id):
    """Read the owner, status and saved boundaries without fetching measurement evidence."""
    with database(store) as db:
        summary = dict(_get_measurement(db, measurement_id, summary=True))
    for field in ("start", "end"):
        raw = summary.pop(field + "_json")
        if raw is not None:
            summary[field] = json.loads(raw)
    return summary


def _refresh_report(db, evaluation_run_id, timestamp):
    from ._evaluation_results import _refresh_report_if_supported

    _refresh_report_if_supported(db, evaluation_run_id, at=timestamp)


def _conflict(db, row, reason, attempted, *, error_type=IdentityConflict):
    issue = record_issue(db, "measurement_identity_conflict", {
        "measurement_id": row["measurement_id"], "reason": reason, "attempted": attempted,
    }, evaluation_run_id=row["evaluation_run_id"], system_id=row["system_id"])
    return error_type(reason, issue_id=issue)


def _measurement_request(value):
    value = json_copy(value)
    _shape(value, ("submission_id", "participant", "purpose", "candidate_run_id", "instance", "connection_id"),
           ("trial_submission_id", "control"), "MeasurementRequest")
    for field in ("submission_id", "candidate_run_id", "instance", "connection_id"):
        text(value[field], field)
    if not isinstance(value["participant"], str):
        raise ValueError("participant must be a string.")
    if value["purpose"] not in ("trial", "final", "auxiliary"):
        raise ValueError("Measurement purpose must be trial, final or auxiliary.")
    if ("trial_submission_id" in value) != (value["purpose"] == "trial"):
        raise ValueError("trial_submission_id is required exactly for trial measurements.")
    if value["purpose"] == "trial":
        text(value["trial_submission_id"], "trial_submission_id")
    if not isinstance(value.get("control", {}), dict):
        raise ValueError("Measurement control must be an object.")
    return value


def _members(db, evaluation):
    members = set()
    for reference in evaluation["instances"]:
        definition = fixed_definition(db, reference, ("TaskInstance", "TaskSuite"))
        members.update([reference] if definition["kind"] == "TaskInstance" else definition["spec"]["instances"])
    return members


def _events(task, background):
    computations = [task["context"], task["score"], *background["checks"]]
    computations.extend(program["context"] for program in background["programs"].values())
    for decision in task["decisions"].values():
        computations.append(decision["observe"])
        if "response" in decision:
            computations.append(decision["response"])
    task_schedules = [task[field] for field in ("reward", "stop") if field in task]
    scheduled = [*task_schedules, *(check for check in background["checks"] if "schedule" in check)]
    return ({source["name"] for computation in [*computations, *task_schedules] for source in computation["sources"].values()
             if source["kind"] == "events"}
            | {trigger["name"] for computation in scheduled for trigger in computation["schedule"].get("on", [])
               if trigger["kind"] == "event"})


def _task(db, measurement):
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    return instance, fixed_definition(db, instance["task"], "Task")["spec"]


def measurement_submission_key(resolution, procedure_id, submission_id):
    """Keep the original Procedure request intact while scoping its storage key.

    A frozen procedure may use the same local name on every launch. Only
    deployments explicitly admitting procedure-local identities opt in.
    """
    if resolution.get("measurement_submission_scope") == "procedure-v1":
        return "procedure-submission:" + request_digest([procedure_id, submission_id])
    return submission_id


def admit_measurement(store, *, service_journal_id, coordinator_id, at=None, reply_when_admitted=True,
                      background_resolutions=None):
    """Persist an authorized procedure's original measure request exactly once.

    This trusted ledger assumes the dispatcher already evaluated the measure
    service's permissions. Assignment scopes retain the fixed Task upper bound;
    every later call still requires arguments_scope and Evaluation.permissions.

    By default admission also freezes the service's ok/measurement_id reply.
    A trusted blocking runtime can set reply_when_admitted=False to persist the
    same admission while leaving reply timing to its handler. That mode never
    changes an existing method result; the handler must reconcile the original
    service journal after its readiness condition is actually confirmed.
    """
    if type(reply_when_admitted) is not bool:
        raise ValueError("reply_when_admitted must be a boolean.")
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        journal = _read_request(db, service_journal_id)
        if journal["channel"] != "service" or journal["method"] != "measure":
            raise ValueError("Expected a procedure service journal for measure.")
        _shape(journal["params"], ("request",), label="measure params")
        request = json_copy(journal["params"]["request"])
        if not isinstance(request, dict):
            raise ValueError("MeasurementRequest must be an object.")
        text(request.get("submission_id"), "submission_id")
        actor = get_actor(db, journal["actor_run_id"])
        run = get_run(db, journal["evaluation_run_id"])
        if (actor["role"] != "procedure" or actor["managed"] or actor["run_id"] != run["procedure_run_id"]
            or actor["evaluation_run_id"] != run["id"]):
            raise ValueError("Only the Evaluation's admitted procedure can own a measurement request.")
        original = {"evaluation_run_id": run["id"], "actor_run_id": actor["run_id"], "request": request}
        storage_id = measurement_submission_key(json.loads(run["resolution_json"]), actor["run_id"],
                                                request["submission_id"])
        existing = db.execute("SELECT measurement_id FROM evaluation_measurements WHERE submission_id=?",
                              (storage_id,)).fetchone()
        if existing:
            row = _get_measurement(db, existing["measurement_id"])
            view = _measurement_view(db, row)
            if encode(view["submission"]) != encode(original):
                conflict = _conflict(db, row, "Measurement submission_id is bound to different owner/request content.",
                                     original, error_type=MeasurementSubmissionConflict)
                # This request cannot own the existing measurement. Commit its rejection
                # with the evidence even when successful admission would defer a reply.
                if journal["terminal"] is None:
                    _reconcile_request(db, service_journal_id, conflict.result, at=timestamp)
            else:
                _guard(db, coordinator_id, row["system_id"])
            result = view
        else:
            request = _measurement_request(request)
            if journal["terminal"] is not None:
                raise ValueError("Cannot create a measurement from an already terminal service request.")
            if (run["admitted_at"] is None or run["activity_ended_at"] is not None
                or run["sealed_at"] is not None or actor["activity_ended_at"] is not None):
                raise ValueError("Measurement admission needs an active admitted procedure and unsealed Evaluation.")
            evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
            if request["instance"] not in _members(db, evaluation):
                raise ValueError("TaskInstance is not a member of this Evaluation.")
            candidate_run = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (request["candidate_run_id"],)).fetchone()
            if candidate_run is None:
                raise ValueError("Measurement requires a previously admitted Candidate run.")
            if candidate_run["evaluation_run_id"] != run["id"] or candidate_run["participant"] != request["participant"]:
                raise ValueError("Candidate run belongs to another Evaluation or participant.")
            if candidate_run["closed_at"] is not None or candidate_run["close_requested_at"] is not None:
                raise ValueError("Candidate run is closing or closed.")
            registered = evaluation["participants"].get(request["participant"])
            if registered is None:
                raise ValueError("Unknown Evaluation participant.")
            from .evaluation_ledger import _candidate_definition

            candidate_version = candidate_run["candidate_version"]
            candidate = _candidate_definition(db, run, request["participant"], candidate_version)
            trial_id = request.get("trial_submission_id")
            prerequisite_time = max(candidate_run["created_at"], journal["accepted_at"])
            if trial_id is not None:
                from ._evaluation_trials import _saved_identity

                trial = db.execute("""SELECT * FROM evaluation_trial_submissions
                    WHERE submission_id=? AND evaluation_run_id=? AND participant=?
                        AND candidate_version=? AND instance_version=?""",
                    (trial_id, run["id"], request["participant"], candidate_version, request["instance"]),
                ).fetchone()
                if trial is None:
                    raise MeasurementRejected("Trial measurement must match an admitted TrialRequest for its Evaluation, participant, Candidate and Task Instance.")
                _saved_identity(db, trial)
                trial_result = json.loads(trial["current_result_json"])
                if (trial_result["status"] not in ("accepted", "running") or trial_result["cancel_requested"] or db.execute(
                    "SELECT 1 FROM evaluation_trial_completions WHERE submission_id=?", (trial_id,),
                ).fetchone() is not None):
                    raise MeasurementRejected("Trial no longer accepts new measurements.")
                prerequisite_time = max(prerequisite_time, trial["accepted_at"])
            instance = fixed_definition(db, request["instance"], "TaskInstance")["spec"]
            if candidate_run["task_version"] != instance["task"]:
                raise ValueError("Candidate run is bound to a different Task.")
            task = fixed_definition(db, instance["task"], "Task")["spec"]
            if request["purpose"] == "final" and not any(
                item["participant"] == request["participant"] and request["instance"] in item["instances"]
                for item in evaluation["assignments"]
            ):
                raise ValueError("Final measurement does not correspond to an Evaluation Assignment.")
            if request["purpose"] == "final" and registered != candidate_version:
                from ._evaluation_candidate_selection import _has_candidate_selection

                if not _has_candidate_selection(db, run["id"], request["participant"], candidate_version):
                    raise MeasurementRejected("Final measurement requires the organizer's selection of the generated Candidate.")
            connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (request["connection_id"],)).fetchone()
            if connection is None or connection["evaluation_run_id"] != run["id"]:
                raise ValueError("Measurement connection must belong to this Evaluation.")
            if connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None:
                raise ValueError("Measurement connection is disconnected or its system termination is confirmed.")
            _guard(db, coordinator_id, connection["system_id"])
            environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
            if environment["environment_interface"] != task["environment_interface"]:
                raise ValueError("Measurement Environment and Task must use the same EnvironmentInterface version.")
            background = instance["background"]
            session = json.loads(connection["session_json"])
            if background["programs"] and (environment["mode"] != "create" or session["clock_mode"] != "external"):
                raise ValueError("BackgroundPrograms require a created system with external clock control.")
            if background["prepare"] and (environment["mode"] != "create" or session["clock_mode"] != "external"):
                raise ValueError("Preparation calls require a created system with external clock control.")
            schedules = [task[field]["schedule"] for field in ("reward", "stop") if field in task]
            schedules.extend(check["schedule"] for check in background["checks"] if "schedule" in check)
            system_schedules = [schedule for schedule in schedules if schedule.get("every", {}).get("clock") == "system"]
            if system_schedules:
                from ._evaluation_advances import _exact_clock_enabled

                stop_schedule = task.get("stop", {}).get("schedule", {})
                if (len(system_schedules) != 1 or system_schedules[0] is not stop_schedule or stop_schedule.get("on")
                        or not _exact_clock_enabled(connection, environment)):
                    raise ValueError("Periodic system-clock schedules require exact provider checkpoints and a standalone Stop schedule.")
                if db.execute("""SELECT 1 FROM evaluation_connections WHERE system_id=?
                    AND connection_id<>? AND disconnected_at IS NULL LIMIT 1""",
                    (connection["system_id"], connection["connection_id"])).fetchone():
                    raise ValueError("System-clock Stop requires exclusive ownership of its callback system.")
            missing = _events(task, background) - set(json.loads(connection["events_json"]))
            if missing:
                raise ValueError(f"Connection does not subscribe required Task events: {sorted(missing)}.")
            implementation = next(item for item in candidate["spec"]["implementations"] if item["task"] == instance["task"])
            actors = {item["binding"]: item for item in db.execute(
                "SELECT * FROM evaluation_actors WHERE candidate_run_id=?", (candidate_run["id"],))}
            if set(actors) != set(implementation["bindings"]):
                raise ValueError("Candidate binding actor identities are incomplete.")
            keys = {"candidate:" + name for name in implementation["bindings"]}
            keys.update("background:" + name for name in background["programs"])
            keys.update(f"prepare:{index}" for index in range(len(background["prepare"])))
            control = request.get("control", {})
            if set(control) - keys:
                raise ValueError("Measurement control contains an unknown source key.")
            schema = json.loads(connection["adapter_description_json"])["control_schema"]
            for key in keys:
                _require_value(control.get(key), schema, "control." + key)
            if timestamp < max(prerequisite_time, connection["opened_at"]):
                raise ValueError("Measurement admission time cannot precede its prerequisites.")
            try:
                _require_time_left(db, run["id"], [request["participant"]], at=at)
            except WallTimeAdmissionRejected as error:
                raise MeasurementRejected(str(error)) from error
            measurement_id = "measurement-" + uuid4().hex
            db.execute("""INSERT INTO evaluation_measurements
                (measurement_id,submission_id,submission_blob,submission_digest,evaluation_run_id,participant,purpose,trial_submission_id,
                 task_instance_version,candidate_version,candidate_run_id,connection_id,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'preparing',?,?)""",
                       (measurement_id, storage_id, put_json(db, original), request_digest(original), run["id"],
                        request["participant"], request["purpose"], trial_id, request["instance"], candidate_version, candidate_run["id"],
                        connection["connection_id"], timestamp, timestamp))
            for name, binding in implementation["bindings"].items():
                decisions = [binding["decision"]] if binding["kind"] == "value" else binding["decisions"]
                scope = {"task": instance["task"], "decisions": decisions}
                db.execute("""INSERT INTO evaluation_control_assignments
                    (assignment_id,measurement_id,source_key,actor_run_id,active,control_blob,granted_scope_json)
                    VALUES (?,?,?,?,0,?,?)""", ("assignment-" + uuid4().hex, measurement_id, "candidate:" + name,
                                               actors[name]["run_id"], put_json(db, control.get("candidate:" + name)), encode(scope)))
            if background["prepare"]:
                from ._evaluation_preparation import _allocate_preparations

                _allocate_preparations(db, _get_measurement(db, measurement_id), background["prepare"], control, timestamp)
            if background["programs"]:
                from ._background_programs import _allocate_programs

                _allocate_programs(db, _get_measurement(db, measurement_id), instance, control,
                                   background_resolutions, journal["journal_id"], timestamp)
            result = _measurement_view(db, _get_measurement(db, measurement_id))
        if conflict is None:
            if reply_when_admitted:
                if journal["terminal"] is None and timestamp < result["created_at"]:
                    raise ValueError("A new service reply cannot precede the original measurement admission.")
                _, conflict = _reconcile_request(db, service_journal_id,
                    {"outcome": "ok", "value": result["measurement_id"]}, at=timestamp)
            if conflict is None and existing is None:
                _refresh_report(db, run["id"], timestamp)
    if conflict:
        raise conflict
    return result


def _assignment(db, assignment_id):
    row = db.execute("SELECT * FROM evaluation_control_assignments WHERE assignment_id=?",
                     (text(assignment_id, "assignment_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown control assignment {assignment_id!r}.")
    return row


def _control_journal(db, assignment, journal_id):
    journal = _read_request(db, journal_id)
    measurement = _get_measurement(db, assignment["measurement_id"])
    if journal["channel"] != "adapter" or journal["method"] != "set_access":
        raise ValueError("Expected a journaled Adapter set_access request.")
    for field in ("connection_id", "environment_version", "evaluation_run_id"):
        if journal[field] != measurement[field]:
            raise ValueError("Control journal has different connection/Environment/Evaluation ownership.")
    params = _shape(journal["params"], ("connection_id", "assignment_id", "expected_revision", "active", "control"),
                    label="set_access params")
    if params["connection_id"] != measurement["connection_id"] or params["assignment_id"] != assignment["assignment_id"]:
        raise ValueError("set_access params target a different connection or assignment.")
    if type(params["active"]) is not bool or type(params["expected_revision"]) is not int or params["expected_revision"] < 0:
        raise ValueError("set_access active/revision have invalid types.")
    if encode(params["control"]) != encode(read_json(db, assignment["control_blob"])):
        raise ValueError("Control acquisition and revocation must retain the original native control value.")
    return journal, measurement


def stage_control_change(store, assignment_id, *, adapter_journal_id, coordinator_id, at=None):
    """Bind persisted set_access intent before dispatch, without claiming success."""
    conflict = None
    with database(store) as db, transaction(db):
        assignment = _assignment(db, assignment_id)
        journal, measurement = _control_journal(db, assignment, adapter_journal_id)
        _guard(db, coordinator_id, measurement["system_id"])
        receipt = journal["progress"].get("control_change")
        if receipt is not None:
            if receipt["assignment_id"] != assignment_id:
                raise ValueError("Control receipt belongs to another assignment.")
        elif assignment["pending_journal_id"] == adapter_journal_id:
            pass
        elif assignment["pending_journal_id"] is not None:
            conflict = _conflict(db, measurement, "Control assignment already has an unresolved pending change.",
                                 {"assignment_id": assignment_id, "adapter_journal_id": adapter_journal_id})
        elif journal["params"]["expected_revision"] != assignment["revision"]:
            conflict = _conflict(db, measurement, "Control assignment expected_revision is stale.", journal["params"])
        else:
            run = get_run(db, measurement["evaluation_run_id"])
            if journal["params"]["active"] and (run["activity_ended_at"] is not None or run["sealed_at"] is not None):
                raise ValueError("Evaluation activity has ended; new control acquisition is forbidden.")
            if measurement["status"] in _TERMINAL:
                raise ValueError("A terminal measurement cannot change control.")
            if journal["params"]["active"] and measurement["status"] == "closing":
                raise ValueError("Closing measurement cannot reacquire control.")
            if journal["params"]["active"] and assignment["source_key"].startswith("prepare:"):
                from ._evaluation_preparation import _require_control_permission

                _require_control_permission(db, measurement, assignment)
            elif journal["params"]["active"] and db.execute(
                    "SELECT 1 FROM evaluation_actors WHERE measurement_id=? AND prepare_index IS NOT NULL LIMIT 1",
                    (measurement["measurement_id"],)).fetchone() is not None:
                from ._evaluation_preparation import _require_preparations

                _require_preparations(db, measurement)
            if journal["terminal"] is not None:
                raise ValueError("Control intent must be staged before dispatch/terminal reconciliation.")
            if journal["params"]["active"]:
                _require_time_left(db, measurement["evaluation_run_id"], [measurement["participant"]], at=at)
            db.execute("UPDATE evaluation_control_assignments SET pending_journal_id=? WHERE assignment_id=?",
                       (adapter_journal_id, assignment_id))
        result = _assignment_view(db, _assignment(db, assignment_id))
    if conflict:
        raise conflict
    return result


def _known_boundary(db, measurement, boundary, *, at=None):
    boundary = json_copy(boundary)
    _boundary(boundary)
    system = db.execute("SELECT * FROM evaluation_systems WHERE system_id=?", (measurement["system_id"],)).fetchone()
    if boundary["position"] > system["last_position"]:
        raise ValueError("Boundary refers to a position not confirmed in this system's local ledger.")
    if at is not None and boundary["wall_time"] > at:
        raise ValueError("Boundary wall_time cannot be later than its recorded confirmation time.")
    return boundary


def _at_least(boundary, previous, label):
    if boundary["position"] < previous["position"] or boundary["wall_time"] < previous["wall_time"]:
        raise ValueError(f"{label} cannot precede its prerequisite boundary.")


def _after_update(measurement, timestamp):
    if timestamp < measurement["updated_at"]:
        raise ValueError("Recorded lifecycle time cannot precede its existing prerequisite facts.")


def confirm_control_change(store, *, adapter_journal_id, coordinator_id, at=None):
    """Apply a confirmed set_access result; unconfirmed/failed never revoke.

    Rejected and unsupported requests leave the previous active/revision facts
    intact and release the pending request. A failed method may still carry a
    complete confirmed control result, which is applied without changing that
    method failure. Failure without such evidence remains pending.
    """
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        journal = _read_request(db, adapter_journal_id)
        if not isinstance(journal["params"], dict) or "assignment_id" not in journal["params"]:
            raise ValueError("Control request needs an assignment_id.")
        assignment = _assignment(db, journal["params"]["assignment_id"])
        journal, measurement = _control_journal(db, assignment, adapter_journal_id)
        _guard(db, coordinator_id, measurement["system_id"])
        receipt = journal["progress"].get("control_change")
        if receipt is not None:
            return receipt
        if assignment["pending_journal_id"] != adapter_journal_id:
            conflict = _conflict(db, measurement, "Control confirmation does not match the staged pending request.",
                                 {"adapter_journal_id": adapter_journal_id})
            result = None
        elif journal["terminal"] is None or (journal["terminal"]["outcome"] == "failed"
                                             and "value" not in journal["terminal"]):
            result = {"assignment_id": assignment["assignment_id"], "confirmed": False,
                      "pending_journal_id": adapter_journal_id}
        else:
            terminal = journal["terminal"]
            _after_update(measurement, timestamp)
            if timestamp < journal["terminal_at"]:
                raise ValueError("Control confirmation time cannot precede its journaled result.")
            if terminal["outcome"] in ("ok", "failed"):
                value = _shape(terminal["value"], ("assignment_id", "revision", "active", "boundary"), label="set_access result")
                if (value["assignment_id"] != assignment["assignment_id"] or type(value["revision"]) is not int
                    or value["revision"] != assignment["revision"] + 1
                    or journal["params"]["expected_revision"] != assignment["revision"]
                    or type(value["active"]) is not bool or value["active"] != journal["params"]["active"]):
                    conflict = _conflict(db, measurement, "Confirmed control revision/active/identity conflicts with staged intent.", value)
                    result = None
                else:
                    boundary = _known_boundary(db, measurement, value["boundary"], at=timestamp)
                    previous = json.loads(assignment["confirmed_boundary_json"]) if assignment["confirmed_boundary_json"] else None
                    if previous:
                        _at_least(boundary, previous, "Confirmed control revision")
                    if not value["active"] and measurement["start_json"]:
                        _at_least(boundary, json.loads(measurement["start_json"]), "Control revocation")
                    db.execute("""UPDATE evaluation_control_assignments SET revision=?,active=?,confirmed_boundary_json=?,
                                  pending_journal_id=NULL WHERE assignment_id=?""",
                               (value["revision"], int(value["active"]), encode(boundary), assignment["assignment_id"]))
                    result = {"assignment_id": assignment["assignment_id"], "confirmed": True,
                              "outcome": terminal["outcome"], "revision": value["revision"],
                              "active": value["active"], "boundary": boundary}
            else:
                db.execute("UPDATE evaluation_control_assignments SET pending_journal_id=NULL WHERE assignment_id=?",
                           (assignment["assignment_id"],))
                result = {"assignment_id": assignment["assignment_id"], "confirmed": False,
                          "outcome": terminal["outcome"], "revision": assignment["revision"], "active": bool(assignment["active"])}
            if conflict is None:
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                           (encode({**journal["progress"], "control_change": result}), adapter_journal_id))
                db.execute("UPDATE evaluation_measurements SET updated_at=? WHERE measurement_id=?",
                           (timestamp, measurement["measurement_id"]))
    if conflict:
        raise conflict
    return result


def _function_input(db, computation_id, measurement, *, owner, pointer, sources, start, end, read_at=None):
    from ._evaluation_computations import _get_computation

    row = _get_computation(db, computation_id)
    if row["evaluation_run_id"] != measurement["evaluation_run_id"] or row["owner_version"] != owner or row["function_pointer"] != pointer:
        raise ValueError("Computation has the wrong Evaluation, definition version or function pointer.")
    if row["finished_at"] is None or row["output_blob"] is None or row["error_json"] is not None:
        raise ValueError("Computation must have a confirmed successful output.")
    if row["finished_at"] < measurement["created_at"]:
        raise ValueError("Computation cannot finish before its measurement is admitted.")
    value = read_json(db, row["input_blob"])
    _shape(value, ("sources", "context"), label="FunctionInput")
    if not isinstance(value["sources"], dict) or set(value["sources"]) != set(sources):
        raise ValueError("Computation source aliases must exactly match the authored Sources.")
    for name, source in value["sources"].items():
        _shape(source, ("available",), ("value",), "SourceResult")
        if type(source["available"]) is not bool or ("value" in source) != source["available"]:
            raise ValueError("SourceResult value is present exactly when available is true.")
        if not source["available"] and sources[name].get("missing", "error") == "error":
            raise ValueError("A required computation source was unavailable.")
    context = _shape(value["context"], ("measurement_id", "measurement_start", "measurement_end", "read_at", "interval"),
                     label="FunctionContext")
    if context["measurement_id"] != measurement["measurement_id"] or context["measurement_start"] != start or context["measurement_end"] != end:
        raise ValueError("Computation context belongs to a different measurement interval.")
    observed = _known_boundary(db, measurement, context["read_at"])
    if observed["wall_time"] > row["finished_at"]:
        raise ValueError("Computation cannot finish before its input read_at boundary.")
    _shape(context["interval"], ("start", "end"), label="FunctionContext.interval")
    if context["interval"] != {"start": observed, "end": observed}:
        raise ValueError("Initial check/context interval must equal its fixed read_at boundary.")
    if read_at is not None and observed != read_at:
        raise ValueError("Task.context must be computed at the saved start boundary.")
    return row, observed, read_json(db, row["output_blob"])


def start_measurement(store, measurement_id, *, coordinator_id, boundary, condition_computation_ids=None, at=None):
    """Write start and running after initial checks and confirmed acquisition.

    Running records the opened interval. Candidate bindings are not ready until
    bind_context_computation records successful Task.context separately.
    """
    timestamp, conflict = finite_time(at), None
    identifiers = json_copy([] if condition_computation_ids is None else condition_computation_ids)
    if not isinstance(identifiers, list) or any(not isinstance(item, str) for item in identifiers) or len(set(identifiers)) != len(identifiers):
        raise ValueError("condition_computation_ids must be distinct computation IDs in declaration order.")
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        boundary = _known_boundary(db, measurement, boundary)
        if measurement["start_json"] is None:
            _, task = _task(db, measurement)
            from ._evaluation_schedules import _system_stop

            if _system_stop(task) is not None:
                from ._evaluation_advances import _exact_clock_poll

                if _exact_clock_poll(db, measurement["connection_id"], boundary, coordinator_id) != boundary:
                    raise ValueError("System-clock Stop requires an authenticated complete callback poll boundary.")
        retained_conditions = json.loads(measurement["condition_records_json"])
        if measurement["start_json"] is not None:
            if json.loads(measurement["start_json"]) != boundary or not set(identifiers).issubset(retained_conditions):
                conflict = _conflict(db, measurement, "Measurement start and initial condition evidence are write-once.",
                                     {"boundary": boundary, "condition_computation_ids": identifiers})
            else:
                instance, _ = _task(db, measurement)
                checks = instance["background"]["checks"]
                if len(identifiers) != len(checks):
                    raise ValueError("Every initial ConditionCheck needs its own successful computation.")
                for index, (identifier, check) in enumerate(zip(identifiers, checks)):
                    computation, observed, output = _function_input(db, identifier, measurement,
                        owner=measurement["task_instance_version"], pointer=f"/spec/background/checks/{index}/compute",
                        sources=check["sources"], start=None, end=None)
                    if output is not True:
                        raise ValueError("Initial ConditionCheck has not confirmed true.")
                    _at_least(boundary, observed, "Measurement start after initial ConditionCheck")
                    if computation["finished_at"] > boundary["wall_time"]:
                        raise ValueError("Initial ConditionCheck completion cannot follow measurement start.")
        else:
            run = get_run(db, measurement["evaluation_run_id"])
            if run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                raise ValueError("Evaluation activity has ended; a new measurement interval cannot start.")
            if measurement["status"] != "preparing":
                raise ValueError("Only a preparing measurement may open its interval.")
            _after_update(measurement, timestamp)
            _known_boundary(db, measurement, boundary, at=timestamp)
            if boundary["wall_time"] < measurement["created_at"]:
                raise ValueError("Start boundary cannot precede measurement admission.")
            instance, task = _task(db, measurement)
            checks = instance["background"]["checks"]
            if instance["background"]["prepare"]:
                from ._evaluation_preparation import _require_preparations

                _require_preparations(db, measurement)
            if instance["background"]["programs"]:
                from ._background_programs import _require_background_started

                _require_background_started(db, measurement, boundary, timestamp)
            if len(identifiers) != len(checks):
                raise ValueError("Every initial ConditionCheck needs its own successful computation.")
            for index, (identifier, check) in enumerate(zip(identifiers, checks)):
                computation, observed, output = _function_input(db, identifier, measurement,
                    owner=measurement["task_instance_version"], pointer=f"/spec/background/checks/{index}/compute",
                    sources=check["sources"], start=None, end=None)
                if output is not True:
                    raise ValueError("Initial ConditionCheck has not confirmed true.")
                _at_least(boundary, observed, "Measurement start after initial ConditionCheck")
                if computation["finished_at"] > boundary["wall_time"]:
                    raise ValueError("Initial ConditionCheck completion cannot follow measurement start.")
            for assignment in db.execute("SELECT * FROM evaluation_control_assignments WHERE measurement_id=?", (measurement_id,)):
                if assignment["source_key"].startswith("prepare:"):
                    _at_least(boundary, json.loads(assignment["confirmed_boundary_json"]), "Start after preparation release")
                    continue
                if not assignment["active"] or assignment["pending_journal_id"] is not None or assignment["confirmed_boundary_json"] is None:
                    raise ValueError("All measurement controls need confirmed active acquisition before start.")
                _at_least(boundary, json.loads(assignment["confirmed_boundary_json"]), "Start after control acquisition")
            _require_time_left(db, measurement["evaluation_run_id"], [measurement["participant"]], at=at)
            db.execute("""UPDATE evaluation_measurements SET status='running',start_json=?,condition_records_json=?,updated_at=?
                          WHERE measurement_id=?""", (encode(boundary), encode(list(dict.fromkeys([*retained_conditions, *identifiers]))), timestamp, measurement_id))
            _refresh_report(db, measurement["evaluation_run_id"], timestamp)
        result = _measurement_view(db, _get_measurement(db, measurement_id))
    if conflict:
        raise conflict
    return result


def bind_context_computation(store, measurement_id, computation_id, *, coordinator_id, at=None):
    """Record successful shared context; this does not submit any on_start call."""
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        if measurement["context_computation_id"] is not None:
            if measurement["context_computation_id"] != computation_id:
                conflict = _conflict(db, measurement, "Measurement context computation is write-once.", {"computation_id": computation_id})
        else:
            if measurement["status"] != "running" or measurement["start_json"] is None:
                raise ValueError("Context readiness requires an open, running measurement.")
            instance, task = _task(db, measurement)
            start = json.loads(measurement["start_json"])
            computation, _, output = _function_input(db, computation_id, measurement, owner=instance["task"], pointer="/spec/context/project",
                                           sources=task["context"]["sources"], start=start, end=None, read_at=start)
            _after_update(measurement, timestamp)
            if timestamp < computation["finished_at"]:
                raise ValueError("Context attachment cannot precede the computation's finished_at.")
            _require_value(output, task["context"]["schema"], "Task.context output")
            db.execute("UPDATE evaluation_measurements SET context_computation_id=?,updated_at=? WHERE measurement_id=?",
                       (computation_id, timestamp, measurement_id))
            _refresh_report(db, measurement["evaluation_run_id"], timestamp)
        result = _measurement_view(db, _get_measurement(db, measurement_id))
    if conflict:
        raise conflict
    return result


def _closing_failure(db, measurement):
    for identifier in json.loads(measurement["issues_json"]):
        issue = db.execute("SELECT kind,evidence_blob FROM evaluation_evidence_issues WHERE issue_id=?", (identifier,)).fetchone()
        if issue and issue["kind"] == "measurement_closing_failure" and read_json(db, issue["evidence_blob"]).get("measurement_id") == measurement["measurement_id"]:
            return True
    return False


def request_measurement_close(store, measurement_id, reason, *, coordinator_id, at=None):
    """Stop admission of new work; preserve first reason and later mandated failure."""
    if not isinstance(reason, str) or reason not in _REASONS:
        raise ValueError("Unknown measurement closing reason.")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        return _request_measurement_close(db, measurement, reason, timestamp)


def _request_measurement_close(db, measurement, reason, timestamp):
    measurement_id = measurement["measurement_id"]
    if measurement["status"] in _TERMINAL:
        return _measurement_view(db, measurement)
    if reason == "unsupported" and measurement["start_json"] is not None:
        raise ValueError("Unsupported is a pre-start capability/condition outcome.")
    if _REASONS[reason] == "completed" and measurement["start_json"] is None:
        raise ValueError("A measurement cannot complete normally before its interval starts.")
    if measurement["status"] == "closing":
        if reason == "failed" and measurement["closing_reason"] != "failed" and not _closing_failure(db, measurement):
            _after_update(measurement, timestamp)
            identifier = record_issue(db, "measurement_closing_failure", {
                "measurement_id": measurement_id, "first_reason": measurement["closing_reason"], "later_reason": "failed",
            }, evaluation_run_id=measurement["evaluation_run_id"], system_id=measurement["system_id"])
            issues = [*json.loads(measurement["issues_json"]), identifier]
            db.execute("UPDATE evaluation_measurements SET issues_json=?,updated_at=? WHERE measurement_id=?",
                       (encode(issues), timestamp, measurement_id))
            _refresh_report(db, measurement["evaluation_run_id"], timestamp)
    else:
        _after_update(measurement, timestamp)
        db.execute("UPDATE evaluation_measurements SET status='closing',closing_reason=?,updated_at=? WHERE measurement_id=?",
                   (reason, timestamp, measurement_id))
        _refresh_report(db, measurement["evaluation_run_id"], timestamp)
    return _measurement_view(db, _get_measurement(db, measurement_id))


def _confirmed_measurement_end(db, measurement, boundary, timestamp):
    if measurement["status"] != "closing":
        raise ValueError("Measurement must enter closing before sealing.")
    _after_update(measurement, timestamp)
    assignments = db.execute("SELECT * FROM evaluation_control_assignments WHERE measurement_id=?",
                             (measurement["measurement_id"],)).fetchall()
    if any(item["active"] or item["pending_journal_id"] is not None for item in assignments):
        raise ValueError("Control revocation is not confirmed; measurement remains closing.")
    if measurement["start_json"] is None:
        if boundary is not None:
            raise ValueError("A never-started measurement must retain absent start and end.")
        return None
    if boundary is None:
        raise ValueError("An opened measurement requires a confirmed end Boundary.")
    boundary = _known_boundary(db, measurement, boundary, at=timestamp)
    _at_least(boundary, json.loads(measurement["start_json"]), "End boundary after measurement start")
    for assignment in assignments:
        confirmed = json.loads(assignment["confirmed_boundary_json"])
        _at_least(boundary, confirmed, "End boundary after control revocation")
    return boundary


def stage_measurement_end(store, measurement_id, *, coordinator_id, boundary, at=None):
    """Freeze a revoked measurement's end for final Task computations."""
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        saved = measurement["end_json"]
        if saved is not None:
            if json.loads(saved) != json_copy(boundary):
                conflict = _conflict(db, measurement, "Measurement end is write-once.", {"boundary": boundary})
        elif measurement["status"] not in _TERMINAL:
            boundary = _confirmed_measurement_end(db, measurement, boundary, timestamp)
            if boundary is not None:
                db.execute("UPDATE evaluation_measurements SET end_json=?,updated_at=? WHERE measurement_id=?",
                           (encode(boundary), timestamp, measurement_id))
        elif boundary is not None:
            conflict = _conflict(db, measurement, "Measurement end is write-once.", {"boundary": boundary})
        result = _measurement_view(db, _get_measurement(db, measurement_id))
    if conflict:
        raise conflict
    return result


def finish_measurement(store, measurement_id, *, coordinator_id, boundary=None, at=None):
    """Seal after control revocation and scheduled Task computations complete.

    Accepted calls can continue under their original identities. Sealing does
    not assert their success, result completeness, or lack of physical effects.
    """
    from ._evaluation_schedules import _require_schedule_completion

    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        expected = None if measurement["end_json"] is None else json.loads(measurement["end_json"])
        if measurement["status"] in _TERMINAL or expected is not None:
            if boundary is not None and expected != json_copy(boundary):
                conflict = _conflict(db, measurement, "Measurement end is write-once.", {"boundary": boundary})
            boundary = expected
        if measurement["status"] not in _TERMINAL and conflict is None:
            boundary = _confirmed_measurement_end(db, measurement, boundary, timestamp)
            _require_schedule_completion(db, measurement)
            from ._background_programs import _require_background_ended

            _require_background_ended(db, measurement)
            status = "failed" if _closing_failure(db, measurement) else _REASONS[measurement["closing_reason"]]
            # A delayed confirmation can still attest to an on-time boundary.
            # A known late boundary cannot be reported as normal completion.
            if boundary is not None:
                deadline = _hard_deadline(db, measurement["evaluation_run_id"], [measurement["participant"]])
                if deadline is not None and boundary["wall_time"] > deadline:
                    identifier = record_issue(db, "measurement_deadline_missed", {
                        "measurement_id": measurement_id, "deadline": deadline, "boundary": boundary,
                        "closing_reason": measurement["closing_reason"],
                    }, evaluation_run_id=measurement["evaluation_run_id"], system_id=measurement["system_id"])
                    issues = [*json.loads(measurement["issues_json"]), identifier]
                    db.execute("UPDATE evaluation_measurements SET issues_json=? WHERE measurement_id=?",
                               (encode(issues), measurement_id))
                    if status == "completed":
                        status = "failed"
            from ._evaluation_preparation import _close_preparations

            _close_preparations(db, measurement, timestamp)
            db.execute("UPDATE evaluation_measurements SET status=?,end_json=?,updated_at=? WHERE measurement_id=?",
                       (status, None if boundary is None else encode(boundary), timestamp, measurement_id))
            _refresh_report(db, measurement["evaluation_run_id"], timestamp)
        result = _measurement_view(db, _get_measurement(db, measurement_id))
    if conflict:
        raise conflict
    return result
