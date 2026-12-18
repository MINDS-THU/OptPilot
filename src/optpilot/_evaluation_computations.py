"""Fixed function inputs and observed results in the trusted runtime ledger.

This module does not select Sources, authorize data, or run a function. The
owning service checks the purpose-specific input/output contract. It calls this
module to preserve exactly the calculation it admitted and the result it
observed. Backend attempts can be linked separately, without duplicating input.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._evaluation_requests import _read_request
from ._evaluation_store import (
    IdentityConflict, finite_time, get_run, json_copy, put_json, read_json,
    record_issue, text,
)
from ._experiment_store import database, encode, transaction
from .definition_store import _read_record, _validate_links


_ABSENT = object()
_GENERATOR_TRIAL_CAUSE = "generator-trial-service:"
_TRIAL_FEEDBACK_CAUSE = "trial-feedback:"
_CLOCK_THRESHOLD_RESOLUTION = "optpilot.schedule-clock-threshold.v1"


def _escape(value):
    return value.replace("~", "~0").replace("/", "~1")


def _function_slots(document):
    """Enumerate declared function slots, never lookalikes inside business JSON."""
    slots, spec = {}, document["spec"]

    def add(pointer, container, name):
        if name in container:
            slots[pointer + "/" + name] = container[name]

    def decision(pointer, value):
        for name in ("map", "arguments_scope"):
            add(pointer, value, name)
        add(pointer + "/observe", value["observe"], "project")
        if "response" in value:
            add(pointer + "/response", value["response"], "project")

    if document["kind"] == "Task":
        add("/spec/context", spec["context"], "project")
        add("/spec/score", spec["score"], "compute")
        if "reward" in spec:
            add("/spec/reward", spec["reward"], "compute")
        if "stop" in spec and "source" in spec["stop"]["compute"]:
            add("/spec/stop", spec["stop"], "compute")
        for name, value in spec["decisions"].items():
            decision("/spec/decisions/" + _escape(name), value)
    elif document["kind"] == "TaskInstance":
        background = spec["background"]
        for index, check in enumerate(background["checks"]):
            add(f"/spec/background/checks/{index}", check, "compute")
        for name, program in background["programs"].items():
            pointer = "/spec/background/programs/" + _escape(name)
            add(pointer + "/context", program["context"], "project")
            decision(pointer + "/decision", program["decision"])
    elif document["kind"] == "Evaluation":
        add("/spec", spec, "permissions")
        add("/spec/report", spec["report"], "aggregate")
        add("/spec/budget", spec["budget"], "allocate")
        for name, trial in spec["trials"].items():
            add("/spec/trials/" + _escape(name), trial, "feedback")
    return slots


def _owned_function(db, run, owner, pointer):
    pending, seen, found = [run["evaluation_version"]], set(), None
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        seen.add(ref)
        _, record = _read_record(db, ref)
        if ref == owner:
            found = record["document"]
        pending.extend(record["dependencies"])
    if found is None:
        raise ValueError("The function owner is outside this Evaluation's fixed definition closure.")
    _validate_links(db, found)
    function = _function_slots(found).get(pointer)
    if function is None:
        raise ValueError("function_pointer must identify a declared FunctionRef, not business JSON or a ProgramRef.")
    return function


def _get_computation(db, computation_id):
    row = db.execute("SELECT * FROM evaluation_computations WHERE computation_id=?",
                     (text(computation_id, "computation_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown computation {computation_id!r}.")
    return row


def _view(db, row):
    result = dict(row)
    result["input"] = read_json(db, result["input_blob"])
    if result["output_blob"] is not None:
        result["output"] = read_json(db, result["output_blob"])
    for name in ("resolution", "attempts", "error"):
        value = result.pop(name + "_json")
        result[name] = None if value is None else json.loads(value)
    return result


def read_computation(store, computation_id):
    with database(store) as db:
        db.execute("BEGIN")
        return _view(db, _get_computation(db, computation_id))


def computation_measurement_ids(store, computation_id):
    """Return only measurements proven by an exact, fixed calculation contract.

    Source functions use validated FunctionContext ownership. Scores require
    their original admitted score request/input. Call calculations require the
    saved call cause and its exact map/scope/permissions input. Other purposes
    have no implicit measurement association, regardless of their business JSON.
    """
    from ._evaluation_sources import _source_input_records

    with database(store) as db:
        db.execute("BEGIN")
        row = _get_computation(db, computation_id)
        value = read_json(db, row["input_blob"])
        if row["purpose"] == "permissions" and row["cause_key"].startswith("candidate-service:"):
            from ._candidate_services import _candidate_permission_measurement_ids

            return _candidate_permission_measurement_ids(db, row)
        if row["purpose"] in ("decision_observe", "decision_response"):
            from ._evaluation_projections import _projection_measurement_ids

            return _projection_measurement_ids(db, row)
        if row["purpose"] in ("task_reward", "task_stop", "scheduled_condition"):
            from ._evaluation_schedules import _schedule_measurement_ids

            return _schedule_measurement_ids(db, row)
        if row["purpose"] in ("context", "initial_check", "background_context"):
            if not isinstance(value, dict) or not isinstance(value.get("context"), dict):
                raise ValueError("Source computation lacks its fixed measurement context.")
            measurement, slot, _, _ = _source_input_records(db, value["context"].get("measurement_id"),
                row["owner_version"], row["function_pointer"], value, historical=True)
            if measurement["evaluation_run_id"] != row["evaluation_run_id"] or slot != row["purpose"]:
                raise ValueError("Source computation belongs to a different Evaluation or function slot.")
            return [measurement["measurement_id"]]
        if row["purpose"] == "score":
            from ._evaluation_results import _score, _score_task

            admitted = db.execute("SELECT score_id FROM evaluation_scores WHERE service_journal_id=?",
                                  (row["cause_journal_id"],)).fetchone()
            if admitted is None:
                raise ValueError("Score computation requires its original admitted score cause.")
            score = _score(db, admitted["score_id"])
            owner, _ = _score_task(db, score["task_instance_version"])
            if (row["evaluation_run_id"] != score["evaluation_run_id"] or row["owner_version"] != owner
                    or row["function_pointer"] != "/spec/score/compute" or row["input_blob"] != score["frozen_input_blob"]):
                raise ValueError("Score computation differs from its admitted owner/function/input.")
            return score["measurement_ids"]
        if row["purpose"] == "call_prepare_permissions":
            from ._evaluation_preparation import _permission_measurements

            return _permission_measurements(db, row, value)
        if row["purpose"] in ("call_map", "call_scope", "call_permissions"):
            from ._evaluation_calls import _call_decision, _decision_location, _definitions, _get_call, _request_data
            from ._evaluation_measurements import _get_measurement
            from ._evaluation_store import get_actor

            step = row["purpose"][5:]
            prefix, suffix = "call:", ":" + step
            if not row["cause_key"].startswith(prefix) or not row["cause_key"].endswith(suffix):
                raise ValueError("Call computation lacks its exact saved call cause.")
            call = _get_call(db, row["cause_key"][len(prefix):-len(suffix)])
            measurement = _get_measurement(db, call["measurement_id"])
            actor = get_actor(db, call["actor_run_id"])
            instance, task, binding, _ = _definitions(db, measurement, actor)
            submission = read_json(db, call["submission_blob"])
            decision_name, decision = _call_decision(db, call, actor, task, binding)
            owner, pointer = _decision_location(instance, measurement, actor, decision_name)
            if step == "map":
                if "map" not in decision:
                    raise ValueError("This call's Decision has no map function.")
                pointer += "/map"
                expected = {"operation": call["operation"], "value": submission["value"],
                            "request": _request_data(db, call), "parameters": instance["parameters"]}
            elif step == "scope":
                if call["arguments_blob"] is None:
                    raise ValueError("Call scope requires its already fixed arguments.")
                pointer += "/arguments_scope"
                expected = {"operation": call["operation"], "arguments": read_json(db, call["arguments_blob"]),
                            "request": _request_data(db, call), "parameters": instance["parameters"]}
            else:
                owner, pointer = get_run(db, call["evaluation_run_id"])["evaluation_version"], "/spec/permissions"
                expected = {"principal": json.loads(call["principal_json"]), "service": "submit_value",
                            "arguments": {key: item for key, item in submission.items() if key != "type"}}
            if (row["evaluation_run_id"] != call["evaluation_run_id"] or row["owner_version"] != owner
                    or row["function_pointer"] != pointer or encode(value) != encode(expected)):
                raise ValueError("Call computation differs from its saved owner/function/input.")
            return [call["measurement_id"]]
        return []


def _conflict(db, row, original, attempted):
    issue = record_issue(db, "computation_identity_conflict", {
        "computation_id": row["computation_id"], "original": original, "attempted": attempted,
    }, evaluation_run_id=row["evaluation_run_id"])
    return IdentityConflict("The computation already has different fixed content.", issue_id=issue)


def admit_computation(
    store, evaluation_run_id, *, purpose, owner_version, function_pointer,
    cause_key, input, resolution, cause_journal_id=None, source_measurement_id=None,
):
    """Freeze a calculation once by (Evaluation run, internal cause key).

    A new intentional calculation uses a new cause key. ``purpose`` labels the
    owning service's step; it grants no access. The canonical input is shared by
    reference with score/report records when they use this same calculation.
    ``source_measurement_id`` opts a context/initial-check calculation into
    source-input validation and atomic selected-record attachment, before any
    function attempt. Failed calculations retain the records already consumed.
    """
    if isinstance(cause_key, str) and cause_key.startswith(_GENERATOR_TRIAL_CAUSE):
        raise ValueError("Generator trial permissions require protected service admission.")
    if isinstance(cause_key, str) and cause_key.startswith(_TRIAL_FEEDBACK_CAUSE):
        raise ValueError("Trial feedback requires protected completion admission.")
    with database(store) as db, transaction(db):
        result, conflict = _admit_computation(db, evaluation_run_id, purpose=purpose, owner_version=owner_version,
            function_pointer=function_pointer, cause_key=cause_key, input=input, resolution=resolution,
            cause_journal_id=cause_journal_id, source_measurement_id=source_measurement_id)
    if conflict is not None:
        raise conflict
    return result


def _admit_computation(
    db, evaluation_run_id, *, purpose, owner_version, function_pointer,
    cause_key, input, resolution, cause_journal_id=None, source_measurement_id=None,
):
    """Admit a calculation within the caller's owning transaction."""
    for name, value in (("purpose", purpose), ("owner_version", owner_version),
                        ("function_pointer", function_pointer), ("cause_key", cause_key)):
        text(value, name)
    if purpose in ("task_reward", "task_stop", "scheduled_condition"):
        raise ValueError("Task schedules must use protected trigger admission.")
    input, resolution = json_copy(input), json_copy(resolution)
    if not isinstance(resolution, dict):
        raise ValueError("resolution must be a JSON object.")
    if cause_journal_id is not None:
        text(cause_journal_id, "cause_journal_id")
    if source_measurement_id is not None:
        text(source_measurement_id, "source_measurement_id")
        if purpose not in ("context", "initial_check", "background_context"):
            raise ValueError("source_measurement_id applies only to context and initial_check calculations or BackgroundProgram context.")
    elif purpose == "background_context":
        raise ValueError("BackgroundProgram context requires its original measurement.")
    attempted = {"purpose": purpose, "owner_version": owner_version,
                 "function_pointer": function_pointer, "cause_journal_id": cause_journal_id,
                 "input": input, "resolution": resolution}
    conflict = None
    run = get_run(db, evaluation_run_id)
    row = db.execute("SELECT * FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                     (evaluation_run_id, cause_key)).fetchone()
    if row is not None:
        saved = _view(db, row)
        original = {name: saved[name] for name in attempted}
        if encode(original) != encode(attempted):
            conflict = _conflict(db, row, original, attempted)
        elif source_measurement_id is not None:
            from ._evaluation_sources import _source_input_records

            measurement, slot, _, _ = _source_input_records(db, source_measurement_id, owner_version,
                                                          function_pointer, input, historical=True)
            if measurement["evaluation_run_id"] != evaluation_run_id or slot != purpose:
                raise ValueError("Source computation belongs to a different Evaluation or function slot.")
    else:
        if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
            raise ValueError("A new calculation requires an admitted, unsealed Evaluation whose activity has not ended.")
        _owned_function(db, run, owner_version, function_pointer)
        if purpose == "call_prepare_permissions":
            from ._evaluation_preparation import _permission_measurements

            _permission_measurements(db, {**attempted, "evaluation_run_id": evaluation_run_id, "cause_key": cause_key}, input)
        if source_measurement_id is not None:
            from ._evaluation_sources import _attach_record_ids, _source_input_records

            measurement, slot, _, selected = _source_input_records(db, source_measurement_id, owner_version,
                                                                 function_pointer, input)
            if measurement["evaluation_run_id"] != evaluation_run_id or slot != purpose:
                raise ValueError("Source computation belongs to a different Evaluation or function slot.")
            _attach_record_ids(db, source_measurement_id, selected)
        if cause_journal_id is not None:
            cause = _read_request(db, cause_journal_id)
            if cause["evaluation_run_id"] != evaluation_run_id:
                raise ValueError("The calculation's cause belongs to another Evaluation.")
        computation_id = "computation-" + uuid4().hex
        db.execute(
            """INSERT INTO evaluation_computations
               (computation_id,evaluation_run_id,purpose,owner_version,function_pointer,
                cause_journal_id,cause_key,input_blob,resolution_json)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (computation_id, evaluation_run_id, purpose, owner_version, function_pointer,
             cause_journal_id, cause_key, put_json(db, input), encode(resolution)),
        )
        if source_measurement_id is not None and purpose == "initial_check":
            conditions = json.loads(measurement["condition_records_json"])
            db.execute("UPDATE evaluation_measurements SET condition_records_json=? WHERE measurement_id=?",
                       (encode([*conditions, computation_id]), source_measurement_id))
        row = _get_computation(db, computation_id)
    result = _view(db, row)
    return result, conflict


def finish_computation(store, computation_id, *, output=_ABSENT, error=_ABSENT, at=None):
    """Record exactly one observed output or failure, including JSON null output.

    Function-specific result validation is the owning service's responsibility;
    preserve invalid raw outputs here so they remain available for diagnosis.
    """
    if (output is _ABSENT) == (error is _ABSENT):
        raise ValueError("Supply exactly one of output or error.")
    attempted = {"output": json_copy(output)} if output is not _ABSENT else {"error": json_copy(error)}
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        row = _get_computation(db, computation_id)
        if row["finished_at"] is not None:
            original = ({"output": read_json(db, row["output_blob"])} if row["output_blob"] is not None
                        else {"error": json.loads(row["error_json"])})
            if encode(original) != encode(attempted):
                conflict = _conflict(db, row, original, attempted)
        else:
            minimum = get_run(db, row["evaluation_run_id"])["admitted_at"]
            if row["cause_journal_id"] is not None:
                minimum = max(minimum, _read_request(db, row["cause_journal_id"])["accepted_at"])
            if timestamp < minimum:
                raise ValueError("Computation finish time precedes its Evaluation or cause request.")
            db.execute(
                """UPDATE evaluation_computations SET output_blob=?,error_json=?,finished_at=?
                   WHERE computation_id=?""",
                (put_json(db, attempted["output"]) if "output" in attempted else None,
                 encode(attempted["error"]) if "error" in attempted else None, timestamp, computation_id),
            )
        row = _get_computation(db, computation_id)
        if conflict is None and row["purpose"] in ("task_reward", "task_stop", "scheduled_condition"):
            from ._evaluation_schedules import _settle_scheduled_computation

            _settle_scheduled_computation(db, row, timestamp)
        result = _view(db, row)
    if conflict is not None:
        raise conflict
    return result


def record_computation_attempt(store, computation_id, execution_id):
    """Associate a known backend attempt; preserve its independent state/result."""
    with database(store) as db, transaction(db):
        row = _get_computation(db, computation_id)
        if (row["purpose"] == "task_stop"
                and json.loads(row["resolution_json"]).get("format") == _CLOCK_THRESHOLD_RESOLUTION):
            raise ValueError("A system-clock threshold has no backend execution attempt.")
        execution = db.execute("SELECT * FROM evaluation_executions WHERE execution_id=?",
                               (text(execution_id, "execution_id"),)).fetchone()
        if execution is None:
            raise ValueError("Unknown computation execution.")
        links = json.loads(execution["links_json"])
        if {"kind": "evaluation_run", "id": row["evaluation_run_id"]} not in links:
            raise ValueError("The execution must explicitly link this calculation's Evaluation.")
        attempts = json.loads(row["attempts_json"])
        if execution_id not in attempts:
            attempts.append(execution_id)
            db.execute("UPDATE evaluation_computations SET attempts_json=? WHERE computation_id=?",
                       (encode(attempts), computation_id))
        return _view(db, _get_computation(db, computation_id))
