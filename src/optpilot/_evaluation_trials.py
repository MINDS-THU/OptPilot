"""Authenticated admission and Generator-owned reads of durable TrialRequests.

The trusted transport supplies the authenticated actor identity separately from
the wire frame. It may resume the bound permissions computation and reconcile
the submission after a lost response. Trial admission never starts a measure.
"""

from __future__ import annotations

import json

from ._content_identity import request_digest
from ._evaluation_computations import (
    _GENERATOR_TRIAL_CAUSE, _admit_computation, _get_computation, _view as _computation_view,
)
from ._evaluation_measurements import _members
from ._evaluation_requests import _accept_request, _read_request, _reconcile_request
from ._evaluation_store import finite_time, fixed_definition, get_actor, get_run, json_copy, put_json, read_json, record_issue
from ._experiment_store import database, encode, transaction
from ._procedure_contract import request_value, text
from .definition_resources import _resource_ref
from .definition_store import _read_record, read_definition
from .function_runtime import resolve_function_runtime
from .sdk.protocol import DEFAULT_MAX_LINE_BYTES, error_result


_RESOLUTION = "generator_trial_service"
_FORMAT = "optpilot.generator-trial-service.v1"
_POINTER = "/spec/permissions"
_GENERATOR_FIELDS = {
    "publish_candidate": "candidate", "submit_trial": "request", "get_trial": "submission_id",
    "poll_trials": "submission_ids", "cancel_trial": "submission_id", "finish": "candidates",
    "save_artifact": "path", "read_artifact": "ref", "use_tool": None,
}


def trial_service_resolution(store, *, evaluation_version, permission_backend):
    """Freeze this contract under the generator_trial_service admission key."""
    evaluation = read_definition(store, evaluation_version, expected_kind="Evaluation")["document"]["spec"]
    return {
        "format": _FORMAT,
        "owner_version": evaluation_version,
        "function": json_copy(evaluation["permissions"]),
        "backend_binding": json_copy(permission_backend.binding(store)),
        "backend_description": json_copy(permission_backend.describe()),
    }


def _generator(db, actor_run_id):
    actor = get_actor(db, actor_run_id)
    run = get_run(db, actor["evaluation_run_id"])
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    if (run["admitted_at"] is None or actor["managed"] or actor["role"] != "generator"
            or evaluation["participants"].get(actor["participant"]) != actor["definition_version"]
            or actor["definition_pointer"] != "/spec/program" or actor["options_json"] is None
            or any(actor[name] is not None for name in ("candidate_run_id", "binding", "measurement_id", "prepare_index"))):
        raise ValueError("Trial services require an admitted CandidateGenerator actor.")
    generator = fixed_definition(db, actor["definition_version"], "CandidateGenerator")["spec"]
    if actor["options_json"] != encode(generator["options"]):
        raise ValueError("Generator options differ from the fixed CandidateGenerator.")
    return actor, run, evaluation


def _resolution(run, evaluation):
    resolution = json.loads(run["resolution_json"]).get(_RESOLUTION)
    fields = {"format", "owner_version", "function", "backend_binding", "backend_description"}
    if (type(resolution) is not dict or set(resolution) != fields or resolution["format"] != _FORMAT
            or resolution["owner_version"] != run["evaluation_version"]
            or resolution["function"] != evaluation["permissions"]):
        raise ValueError("Trial service permissions were not fixed before Evaluation admission.")
    return resolution


def _active(actor, run):
    return actor["activity_ended_at"] is None and run["activity_ended_at"] is None and run["sealed_at"] is None


def _procedure_active(db, run):
    return get_actor(db, run["procedure_run_id"])["activity_ended_at"] is None


def _trial_request(params):
    if set(params) != {"request"} or type(params["request"]) is not dict:
        raise ValueError("submit_trial params must contain exactly one TrialRequest.")
    request = params["request"]
    if set(request) != {"submission_id", "candidate", "instance"}:
        raise ValueError("TrialRequest requires submission_id, candidate and instance.")
    for field, value in request.items():
        text(value, "TrialRequest." + field)
    return request


def _generator_params(method, params):
    if method == "submit_trial":
        return _trial_request(params)
    if method == "use_tool":
        if set(params) != {"backend", "tool", "arguments"}:
            raise ValueError("use_tool requires exactly backend, tool and arguments.")
        text(params["backend"], "tool backend")
        text(params["tool"], "tool name")
        return
    field = _GENERATOR_FIELDS[method]
    if set(params) != {field}:
        raise ValueError("Generator service parameters contain incorrect fields.")
    value = params[field]
    if field in ("submission_id", "path"):
        text(value, field)
    elif field == "ref":
        _resource_ref(value)
    elif field == "candidate":
        if not isinstance(value, dict):
            raise ValueError("Candidate must be an object.")
    else:
        if not isinstance(value, list):
            raise ValueError(field + " must be an array.")
        for item in value:
            text(item, field)


def _receipt(journal, actor, run, resolution):
    if (journal["channel"] != "service" or journal["actor_run_id"] != actor["run_id"]
            or journal["scope_id"] != actor["run_id"] or journal["evaluation_run_id"] != run["id"]
            or journal["method"] not in _GENERATOR_FIELDS
            or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))):
        raise ValueError("Trial service journal does not bind the authenticated Generator and request.")
    receipt = journal["progress"].get(_RESOLUTION)
    if (type(receipt) is not dict or set(receipt) != {"request_digest", "contract_digest", "permissions_computation_id"}
            or receipt["request_digest"] != journal["content_digest"]
            or receipt["contract_digest"] != request_digest(resolution)):
        raise ValueError("Trial admission requires the original authenticated service receipt.")
    return receipt


def _save_receipt(db, journal, receipt):
    progress = {**journal["progress"], _RESOLUTION: receipt}
    db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
               (encode(progress), journal["journal_id"]))


def _save_result(db, journal, result):
    saved, conflict = _reconcile_request(db, journal["journal_id"], result)
    if conflict is not None:
        raise conflict
    return saved["terminal"] or saved["unconfirmed"]


def _rejected(db, journal, code, message):
    return _save_result(db, journal, error_result("rejected", code, message))


def accept_trial_service_request(store, actor_run_id, frame):
    """Journal a Generator request from the authenticated transport."""
    frame = request_value(frame, maximum=DEFAULT_MAX_LINE_BYTES)
    with database(store) as db, transaction(db):
        actor, run, evaluation = _generator(db, actor_run_id)
        resolution = _resolution(run, evaluation)
        existing = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='service' AND scope_id=? AND request_id=?",
                              (actor_run_id, frame["id"])).fetchone()
        journal, conflict = _accept_request(
            db, channel="service", scope_id=actor_run_id, request_id=frame["id"], method=frame["method"],
            params=frame["params"], evaluation_run_id=run["id"], actor_run_id=actor_run_id,
        )
        if existing is not None:
            if conflict is None and journal["method"] in _GENERATOR_FIELDS:
                _receipt(journal, actor, run, resolution)
        else:
            _save_receipt(db, journal, {"request_digest": journal["content_digest"],
                                       "contract_digest": request_digest(resolution), "permissions_computation_id": None})
            if journal["method"] not in _GENERATOR_FIELDS:
                _save_result(db, journal, error_result("unsupported", "service_unsupported",
                    "This Generator provider does not offer the requested service."))
            else:
                try:
                    _generator_params(journal["method"], journal["params"])
                except ValueError:
                    _rejected(db, journal, "invalid_params", "Parameters do not satisfy the Generator service contract.")
                else:
                    if not _active(actor, run):
                        _rejected(db, journal, "activity_ended", "Generator or Evaluation activity has ended.")
            journal = _read_request(db, journal["journal_id"])
    if conflict is not None:
        raise conflict
    return journal


def _access(journal, actor):
    return {"principal": {"role": "generator", "run_id": actor["run_id"], "participant": actor["participant"]},
            "service": journal["method"], "arguments": journal["params"]}


def _cause(journal):
    return _GENERATOR_TRIAL_CAUSE + journal["journal_id"] + ":permissions"


def _permission_scope(db, actor_run_id, journal_id):
    actor, run, evaluation = _generator(db, actor_run_id)
    resolution = _resolution(run, evaluation)
    journal = _read_request(db, journal_id)
    receipt = _receipt(journal, actor, run, resolution)
    return actor, run, evaluation, resolution, journal, receipt


def _fixed_runtime(runtime, resolution, access):
    if (runtime.get("function") != resolution["function"] or runtime.get("input_digest") != request_digest(access)
            or runtime.get("grants") != []
            or any(encode(runtime.get(key)) != encode(resolution[key]) for key in ("backend_binding", "backend_description"))):
        raise ValueError("Permission runtime differs from the fixed Evaluation contract.")


def _proof(db, journal, resolution, receipt, actor):
    identity = receipt["permissions_computation_id"]
    if identity is None:
        raise ValueError("Trial admission requires the bound permissions computation.")
    row = _get_computation(db, identity)
    if (row["purpose"] != "permissions" or row["cause_key"] != _cause(journal)
            or row["cause_journal_id"] != journal["journal_id"] or row["evaluation_run_id"] != journal["evaluation_run_id"]
            or row["owner_version"] != resolution["owner_version"] or row["function_pointer"] != _POINTER):
        raise ValueError("Permissions computation is bound to a different TrialRequest.")
    proof = _computation_view(db, row)
    access = _access(journal, actor)
    if encode(proof["input"]) != encode(access):
        raise ValueError("Permissions computation input differs from the authenticated AccessRequest.")
    _fixed_runtime(proof["resolution"], resolution, access)
    return proof


def admit_trial_service_permission(store, actor_run_id, journal_id, *, permission_backend):
    """Bind or resume the exact permissions computation. None means terminal."""
    with database(store) as db:
        db.execute("BEGIN")
        actor, run, _, resolution, journal, receipt = _permission_scope(db, actor_run_id, journal_id)
        if journal["terminal"] is not None:
            return None
        if receipt["permissions_computation_id"] is not None:
            return _proof(db, journal, resolution, receipt, actor)
        active = _active(actor, run)

    access = _access(journal, actor)
    runtime = None
    if active:
        if (permission_backend is None
                or encode(permission_backend.binding(store)) != encode(resolution["backend_binding"])
                or encode(permission_backend.describe()) != encode(resolution["backend_description"])):
            raise ValueError("Permission backend differs from the fixed Evaluation contract.")
        runtime = resolve_function_runtime(
            store, run["id"], owner_version=resolution["owner_version"], function_pointer=_POINTER,
            input=access, grants=[], backend=permission_backend,
        )
        _fixed_runtime(runtime, resolution, access)

    with database(store) as db, transaction(db):
        actor, run, _, resolution, journal, receipt = _permission_scope(db, actor_run_id, journal_id)
        if journal["terminal"] is not None:
            return None
        if receipt["permissions_computation_id"] is not None:
            return _proof(db, journal, resolution, receipt, actor)
        if not _active(actor, run):
            _rejected(db, journal, "activity_ended", "Generator or Evaluation activity has ended.")
            return None
        proof, conflict = _admit_computation(
            db, run["id"], purpose="permissions", owner_version=resolution["owner_version"],
            function_pointer=_POINTER, cause_key=_cause(journal), cause_journal_id=journal_id,
            input=access, resolution=runtime,
        )
        if conflict is None:
            _save_receipt(db, journal, {**receipt, "permissions_computation_id": proof["computation_id"]})
    if conflict is not None:
        raise conflict
    return proof


def _identity(actor_run_id, evaluation_run_id, request):
    return {"actor_run_id": actor_run_id, "evaluation_run_id": evaluation_run_id, "request": request}


def _saved_identity(db, row):
    request = _trial_request({"request": read_json(db, row["request_blob"])})
    identity = _identity(row["actor_run_id"], row["evaluation_run_id"], request)
    if (request["submission_id"] != row["submission_id"] or request["candidate"] != row["candidate_version"]
            or request["instance"] != row["instance_version"] or request_digest(identity) != row["request_digest"]):
        raise ValueError("Saved TrialRequest identity failed its integrity check.")
    return identity


def _result(row):
    result = json.loads(row["current_result_json"])
    fields = {"submission_id", "status", "uncertainty", "cancel_requested", "measurement_ids"}
    if (type(result) is not dict or not fields <= set(result) <= fields | {"feedback", "error"}
            or result["submission_id"] != row["submission_id"]):
        raise ValueError("Saved TrialResult does not match this submission's contract.")
    return result


def _linked_measurements(db, trial):
    rows = db.execute("""SELECT * FROM evaluation_measurements WHERE trial_submission_id=?
                         ORDER BY created_at,measurement_id""", (trial["submission_id"],)).fetchall()
    for row in rows:
        if (row["purpose"] != "trial" or row["task_instance_version"] != trial["instance_version"]
                or any(row[key] != trial[key] for key in ("evaluation_run_id", "participant", "candidate_version"))):
            raise ValueError("Saved measurement does not match its original TrialRequest.")
    return rows


def _current_result(db, trial):
    result = _result(trial)
    if result["status"] not in ("accepted", "running"):
        return result
    measurements = _linked_measurements(db, trial)
    if not measurements:
        return result
    identities = [row["measurement_id"] for row in measurements]
    unknown_call_effect = db.execute(
        """SELECT 1 FROM evaluation_calls WHERE measurement_id IN (SELECT value FROM json_each(?))
           AND (json_extract(state_json,'$.uncertainty') OR json_array_length(state_json,'$.uncertain_about') > 0)
           LIMIT 1""", (encode(identities),),
    ).fetchone() is not None
    unknown_execution_effect = db.execute(
        """SELECT 1 FROM evaluation_executions AS e, json_each(e.links_json) AS l
           WHERE json_extract(e.state_json,'$.uncertainty') AND
              ((json_extract(l.value,'$.kind')='measurement' AND json_extract(l.value,'$.id') IN
                  (SELECT value FROM json_each(?)))
                OR (json_extract(l.value,'$.kind')='call' AND json_extract(l.value,'$.id') IN
                  (SELECT call_id FROM evaluation_calls WHERE measurement_id IN (SELECT value FROM json_each(?)))))
           LIMIT 1""", (encode(identities), encode(identities)),
    ).fetchone() is not None
    return {**result, "status": "running", "measurement_ids": identities,
            "uncertainty": result["uncertainty"] or unknown_call_effect or unknown_execution_effect}


def _candidate_in_closure(db, evaluation_version, candidate):
    pending, seen = [evaluation_version], set()
    while pending:
        version = pending.pop()
        if version == candidate:
            return True
        if version not in seen:
            seen.add(version)
            pending.extend(_read_record(db, version)[1]["dependencies"])
    return False


def _within_trial_count(db, limits, evaluation_run_id, participant):
    limits = [item for item in limits if item["meter"] == "trial_count"
              and ("participant" not in item or item["participant"] == participant)]
    if not limits:
        return True
    counts = {row["participant"]: row["count"] for row in db.execute(
        "SELECT participant, COUNT(*) AS count FROM evaluation_trial_submissions WHERE evaluation_run_id=? GROUP BY participant",
        (evaluation_run_id,),
    )}
    total = sum(counts.values())
    return all((total if "participant" not in item else counts.get(participant, 0)) + 1 <= item["limit"] for item in limits)


def admit_trial_submission(store, actor_run_id, journal_id):
    """Reconcile a submit_trial MethodResult and charge each admitted identity once."""
    with database(store) as db, transaction(db):
        actor, run, evaluation, resolution, journal, receipt = _permission_scope(db, actor_run_id, journal_id)
        if journal["method"] != "submit_trial":
            raise ValueError("Trial submission admission requires the submit_trial service.")
        if journal["terminal"] is not None:
            return journal["terminal"]
        if receipt["permissions_computation_id"] is None and not _active(actor, run):
            return _rejected(db, journal, "activity_ended", "Generator or Evaluation activity has ended.")
        proof = _proof(db, journal, resolution, receipt, actor)
        if proof["finished_at"] is None:
            return _save_result(db, journal, error_result("unconfirmed", "permissions_pending", "Permissions are pending."))
        if proof.get("output") is not True or proof["error"] is not None:
            return _rejected(db, journal, "permission_denied", "Evaluation permission was denied or failed.")

        request = _trial_request(journal["params"])
        submission_id = request["submission_id"]
        identity = _identity(actor_run_id, run["id"], request)
        original = db.execute("SELECT * FROM evaluation_trial_submissions WHERE submission_id=?",
                              (submission_id,)).fetchone()
        if original is not None:
            if (original["actor_run_id"] != actor_run_id or original["evaluation_run_id"] != run["id"]
                    or _saved_identity(db, original) != identity):
                record_issue(db, "trial_identity_conflict", {"attempted": identity}, evaluation_run_id=run["id"])
                return _rejected(db, journal, "identity_conflict", "Submission identity is already in use.")
            return _save_result(db, journal, {"outcome": "ok", "value": _current_result(db, original)})

        if not _active(actor, run) or not _procedure_active(db, run) or actor["finished_candidates_json"] is not None:
            return _rejected(db, journal, "activity_ended", "Generator or Evaluation no longer accepts new trials.")
        participant = actor["participant"]
        grant = evaluation["trials"].get(participant)
        if grant is None or request["instance"] not in grant["instances"] or request["instance"] not in _members(db, evaluation):
            return _rejected(db, journal, "trial_not_granted", "Task Instance is outside this Generator's TrialGrant.")
        from ._evaluation_candidate_selection import _generator_has_candidate

        if (not _candidate_in_closure(db, run["evaluation_version"], request["candidate"])
                and not _generator_has_candidate(db, actor, request["candidate"])):
            return _rejected(db, journal, "candidate_unavailable", "Candidate is unavailable for this trial.")
        if _read_record(db, request["candidate"])[1]["kind"] != "Candidate":
            return _rejected(db, journal, "candidate_incompatible", "TrialRequest requires a Candidate version.")
        candidate = fixed_definition(db, request["candidate"], "Candidate")["spec"]
        instance = fixed_definition(db, request["instance"], "TaskInstance")["spec"]
        if not any(implementation["task"] == instance["task"] for implementation in candidate["implementations"]):
            return _rejected(db, journal, "candidate_incompatible", "Candidate has no implementation for this Task Instance.")
        if not _within_trial_count(db, evaluation["budget"]["limits"], run["id"], participant):
            return _rejected(db, journal, "budget_exhausted", "The trial_count limit would be exceeded.")

        result = {"submission_id": submission_id, "status": "accepted", "uncertainty": False,
                  "cancel_requested": False, "measurement_ids": []}
        db.execute(
            """INSERT INTO evaluation_trial_submissions
                (submission_id,evaluation_run_id,actor_run_id,participant,candidate_version,instance_version,
                 service_journal_id,request_blob,request_digest,accepted_at,current_result_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (submission_id, run["id"], actor_run_id, participant, request["candidate"], request["instance"],
             journal_id, put_json(db, request), request_digest(identity), finite_time(), encode(result)),
        )
        return _save_result(db, journal, {"outcome": "ok", "value": result})


def read_trials(store, actor_run_id, submission_ids):
    """Return only this authenticated Generator's TrialResults in input order."""
    if type(submission_ids) is not list:
        raise ValueError("submission_ids must be an array.")
    with database(store) as db:
        db.execute("BEGIN")
        actor, run, _ = _generator(db, actor_run_id)
        results = []
        for identity in submission_ids:
            row = db.execute(
                """SELECT * FROM evaluation_trial_submissions
                   WHERE submission_id=? AND actor_run_id=? AND evaluation_run_id=? AND participant=?""",
                (text(identity, "submission_id"), actor_run_id, run["id"], actor["participant"]),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown trial submission.")
            _saved_identity(db, row)
            results.append(_current_result(db, row))
        return results


def read_trial(store, actor_run_id, submission_id):
    """Return one actor-owned TrialResult in a consistent snapshot."""
    return read_trials(store, actor_run_id, [submission_id])[0]
