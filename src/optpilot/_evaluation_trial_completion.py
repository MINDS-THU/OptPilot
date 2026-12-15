"""Procedure-owned trial polling and completion, with exact feedback recovery."""

from __future__ import annotations

import json

from ._content_identity import request_digest
from ._evaluation_computations import _TRIAL_FEEDBACK_CAUSE, _admit_computation, _escape, _get_computation
from ._evaluation_executions import _read_execution
from ._evaluation_lifecycle import _program_inactive
from ._evaluation_measurements import _get_measurement, _measurement_view
from ._evaluation_records import _record_view, _shape, _value_issues
from ._evaluation_requests import _read_request
from ._evaluation_results import _score
from ._evaluation_store import finite_time, fixed_definition, get_actor, get_run, put_json, read_json, record_issue, text
from ._evaluation_trials import _linked_measurements, _rejected, _result, _save_result, _saved_identity
from ._experiment_store import database, encode, transaction
from ._procedure_contract import closed
from .function_runtime import resolve_function_runtime, run_computation
from .procedure_services import FORMAT as PROCEDURE_FORMAT, ProcedureService
from .sdk.protocol import error_result


_END = ("succeeded", "failed", "cancelled", "unsupported")
_MEASUREMENT_END = ("completed", "failed", "cancelled", "unsupported")
_EFFECT_END = ("succeeded", "failed", "cancelled", "rejected")
_MEASUREMENT_FIELDS = (
    "measurement_id", "task_instance", "participant", "purpose", "candidate", "candidate_run_id",
    "connection_id", "environment", "system_id", "status", "condition_records", "record_ids", "execution_use", "issues",
)


class _CompletionRejected(ValueError):
    """Business precondition failure without side effects."""


def _procedure_request(db, journal_id, method):
    journal = _read_request(db, journal_id)
    run = get_run(db, journal["evaluation_run_id"])
    actor = get_actor(db, journal["actor_run_id"])
    if (journal["channel"] != "service" or journal["method"] != method
            or actor["managed"] or actor["role"] != "procedure"
            or journal["scope_id"] != actor["run_id"] or run["procedure_run_id"] != actor["run_id"]
            or actor["evaluation_run_id"] != run["id"] or run["admitted_at"] is None
            or actor["definition_version"] != run["evaluation_version"] or actor["definition_pointer"] != "/spec/procedure"
            or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))):
        raise ValueError("Trial procedure services require this Evaluation's admitted procedure.")
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    resolution = json.loads(run["resolution_json"]).get("procedure_services", {})
    receipt = journal["progress"].get("procedure_service", {})
    permission = resolution.get("permissions", {})
    if (receipt.get("handler_dispatched") is not True or receipt.get("format") != PROCEDURE_FORMAT
            or receipt.get("contract_digest") != request_digest(resolution)
            or method not in resolution.get("services", {})
            or permission.get("owner_version") != run["evaluation_version"]
            or permission.get("function") != evaluation["permissions"]):
        raise ValueError("Trial procedure services require the original authorized gateway dispatch.")
    proof = _get_computation(db, receipt["permissions_computation_id"])
    access = {"principal": {"role": "procedure", "run_id": actor["run_id"]},
              "service": method, "arguments": journal["params"]}
    proof_runtime = json.loads(proof["resolution_json"])
    if (proof["cause_journal_id"] != journal_id or proof["cause_key"] != "service:" + journal_id + ":permissions"
            or proof["evaluation_run_id"] != run["id"] or proof["purpose"] != "permissions"
            or proof["owner_version"] != run["evaluation_version"] or proof["function_pointer"] != "/spec/permissions"
            or encode(read_json(db, proof["input_blob"])) != encode(access)
            or proof_runtime.get("function") != evaluation["permissions"]
            or proof_runtime.get("input_digest") != request_digest(access) or proof_runtime.get("grants") != []
            or any(encode(proof_runtime.get(key)) != encode(permission[key]) for key in ("backend_binding", "backend_description"))
            or proof["finished_at"] is None or proof["error_json"] is not None or proof["output_blob"] is None
            or read_json(db, proof["output_blob"]) is not True):
        raise ValueError("Trial procedure services require exact successful permissions evidence.")
    active = run["activity_ended_at"] is None and run["sealed_at"] is None and actor["activity_ended_at"] is None
    return journal, run, evaluation, permission, active


def poll_trial_requests(store, journal_id):
    """Freeze the procedure's snapshot of outstanding TrialRequests under its SDK ID."""
    with database(store) as db, transaction(db):
        journal, run, _, _, active = _procedure_request(db, journal_id, "poll_trial_requests")
        if journal["terminal"] is not None:
            return journal["terminal"]
        if journal["params"] != {}:
            return _rejected(db, journal, "invalid_params", "poll_trial_requests takes no arguments.")
        if not active:
            return _rejected(db, journal, "activity_ended", "The Evaluation procedure has ended.")
        result = []
        for trial in db.execute(
            """SELECT * FROM evaluation_trial_submissions
               WHERE evaluation_run_id=? ORDER BY accepted_at,submission_id""", (run["id"],),
        ):
            snapshot = _result(trial)
            if snapshot["status"] not in _END:
                identity = _saved_identity(db, trial)
                result.append({"request": identity["request"], "cancel_requested": snapshot["cancel_requested"],
                               "principal": {"role": "generator", "run_id": trial["actor_run_id"], "participant": trial["participant"]}})
        return _save_result(db, journal, {"outcome": "ok", "value": result})


def _distinct(values, label):
    if (type(values) is not list or any(type(item) is not str or not item for item in values)
            or len(set(values)) != len(values)):
        raise _CompletionRejected(f"{label} must be an array of distinct nonempty strings.")
    return values


def _completion_params(params):
    _shape(params, ("submission_id", "completion"), label="complete_trial params")
    completion = _shape(params["completion"], ("status", "measurement_ids", "scores"), ("error",), "TrialCompletion")
    submission_id = text(params["submission_id"], "submission_id")
    if completion["status"] not in _END or type(completion["scores"]) is not list:
        raise _CompletionRejected("TrialCompletion status or scores are invalid.")
    _distinct(completion["measurement_ids"], "TrialCompletion.measurement_ids")
    if "error" in completion and type(completion["error"]) is not str:
        raise _CompletionRejected("TrialCompletion.error must be a string.")
    return submission_id, completion


def _measurement_snapshot(db, row):
    value = _measurement_view(db, _get_measurement(db, row["measurement_id"]))
    result = {key: value[key] for key in _MEASUREMENT_FIELDS}
    for key in ("start", "end", "trial_submission_id"):
        if value[key] is not None:
            result[key] = value[key]
    request = value["submission"]["request"]
    if (value["submission"]["evaluation_run_id"] != value["evaluation_run_id"]
            or request["instance"] != value["task_instance"]
            or any(request[key] != value[key] for key in
                   ("purpose", "participant", "trial_submission_id", "candidate_run_id", "connection_id", "submission_id"))):
        raise ValueError("Trial measurement differs from its durable admission.")
    return result


def _effects_settled(db, measurement):
    for use in measurement["execution_use"]:
        if "end" not in use:
            return False
    identity = measurement["measurement_id"]
    if db.execute("""SELECT 1 FROM evaluation_control_assignments
                     WHERE measurement_id=? AND (active OR pending_journal_id IS NOT NULL)""", (identity,)).fetchone():
        return False
    executions = {use["execution_id"] for use in measurement["execution_use"]}
    for call in db.execute("SELECT * FROM evaluation_calls WHERE measurement_id=?", (identity,)):
        state = json.loads(call["state_json"])
        if state["status"] not in _EFFECT_END or state["uncertainty"] or state["uncertain_about"] or state["result_status"] == "pending":
            return False
        executions.update(json.loads(call["execution_ids_json"]))
    for execution in db.execute("""SELECT DISTINCT e.execution_id FROM evaluation_executions e, json_each(e.links_json) link
                                  WHERE (json_extract(link.value,'$.kind')='measurement'
                                         AND json_extract(link.value,'$.id')=?)
                                     OR (json_extract(link.value,'$.kind')='call' AND json_extract(link.value,'$.id') IN
                                         (SELECT call_id FROM evaluation_calls WHERE measurement_id=?))""", (identity, identity)):
        executions.add(execution["execution_id"])
    for execution_id in executions:
        state = _read_execution(db, execution_id)["state"]
        if state["status"] not in _EFFECT_END or state["uncertainty"]:
            return False
    return True


def _scores(db, trial, completion):
    supplied = completion["scores"]
    recorded, seen, covered = [], set(), set()
    allowed = set(completion["measurement_ids"])
    for score in supplied:
        if type(score) is not dict or type(score.get("score_id")) is not str or score["score_id"] in seen:
            raise _CompletionRejected("Each score must provide a distinct saved score_id.")
        seen.add(score["score_id"])
        if db.execute("SELECT 1 FROM evaluation_scores WHERE score_id=? AND evaluation_run_id=?",
                      (score["score_id"], trial["evaluation_run_id"])).fetchone() is None:
            raise _CompletionRejected("A score is unavailable for this trial.")
        saved = _score(db, score["score_id"])
        if saved["result"] is None or encode(score) != encode(saved["result"]):
            raise _CompletionRejected("Each supplied score must match its saved ScoreResult.")
        ids = set(saved["measurement_ids"])
        if (not ids or not ids <= allowed or ids & covered or saved["candidate_version"] != trial["candidate_version"]
                or saved["task_instance_version"] != trial["instance_version"]):
            raise _CompletionRejected("Scores must cover only this trial's listed measurements without overlaps.")
        covered.update(ids)
        recorded.append(saved["result"])
    if completion["status"] == "succeeded" and (
            not recorded or covered != allowed or any(score["status"] != "complete" for score in recorded)):
        raise _CompletionRejected("A successful trial requires complete scores covering each listed measurement.")
    return recorded


def _feedback_input(db, trial, completion):
    linked = {row["measurement_id"]: _measurement_snapshot(db, row)
              for row in _linked_measurements(db, trial)}
    ids, status = completion["measurement_ids"], completion["status"]
    if not set(ids) <= linked.keys():
        raise _CompletionRejected("Each listed measurement must belong to the trial.")
    if any(item["status"] not in _MEASUREMENT_END or not _effects_settled(db, item) for item in linked.values()):
        raise _CompletionRejected("The trial still has unfinished measurements or unsettled effects.")
    if status == "succeeded" and (not ids or set(ids) != linked.keys() or any(
            item["status"] != "completed" or "start" not in item or "end" not in item for item in linked.values())):
        raise _CompletionRejected("A successful trial requires all its measurements to be confirmed completed.")
    if status == "cancelled" and not (_result(trial)["cancel_requested"] or any(
            item["status"] == "cancelled" for item in linked.values())):
        raise _CompletionRejected("The trial has no confirmed cancellation.")
    if status == "unsupported" and linked and not any(item["status"] == "unsupported" for item in linked.values()):
        raise _CompletionRejected("The trial has no confirmed unsupported measurement.")
    measurements = [linked[identity] for identity in ids]
    scores = _scores(db, trial, completion)
    records = {}
    for measurement in measurements:
        for identity in measurement["record_ids"]:
            row = db.execute("""SELECT r.* FROM evaluation_message_records r JOIN evaluation_message_streams s USING(sender_id)
                               WHERE r.record_id=? AND r.system_id=? AND s.environment_version=?""",
                             (identity, measurement["system_id"], measurement["environment"])).fetchone()
            if row is None:
                raise ValueError("A frozen trial record is outside its measurement's system.")
            records[identity] = _record_view(db, row)
    return {"submission_id": trial["submission_id"], "status": status, "candidate": trial["candidate_version"],
            "instance": trial["instance_version"], "measurements": measurements, "records": list(records.values()), "scores": scores}


def _attempt(db, journal, trial):
    journal_id = journal["journal_id"]
    attempt = db.execute("SELECT * FROM evaluation_trial_feedback_attempts WHERE service_journal_id=?", (journal_id,)).fetchone()
    if attempt is not None:
        if attempt["submission_id"] != trial["submission_id"]:
            raise ValueError("Feedback attempt differs from its original TrialRequest.")
        return attempt
    pending = db.execute("""SELECT * FROM evaluation_trial_feedback_attempts
                            WHERE submission_id=? AND feedback_succeeded IS NULL""", (trial["submission_id"],)).fetchone()
    if pending is not None:
        return pending
    db.execute("INSERT INTO evaluation_trial_feedback_attempts(service_journal_id,submission_id) VALUES (?,?)",
               (journal_id, trial["submission_id"]))
    return db.execute("SELECT * FROM evaluation_trial_feedback_attempts WHERE service_journal_id=?", (journal_id,)).fetchone()


def _stage(store, journal_id):
    with database(store) as db, transaction(db):
        journal, run, _, _, active = _procedure_request(db, journal_id, "complete_trial")
        if journal["terminal"] is not None:
            return journal["terminal"], None
        try:
            submission_id, completion = _completion_params(journal["params"])
        except ValueError as error:
            return _rejected(db, journal, "invalid_params", str(error)), None
        trial = db.execute("SELECT * FROM evaluation_trial_submissions WHERE submission_id=? AND evaluation_run_id=?",
                           (submission_id, run["id"])).fetchone()
        if trial is None:
            return _rejected(db, journal, "trial_unavailable", "Trial submission is unavailable."), None
        _saved_identity(db, trial)
        frozen = db.execute("SELECT * FROM evaluation_trial_completions WHERE submission_id=?", (submission_id,)).fetchone()
        if trial["abandoned_at"] is not None:
            return _rejected(db, journal, "trial_closed", "The trial was closed after its procedure ended."), None
        if frozen is not None:
            if encode(read_json(db, frozen["completion_blob"])) != encode(completion):
                return _rejected(db, journal, "identity_conflict", "Trial completion was already fixed."), None
            if "feedback" in _result(trial):
                return _save_result(db, journal, {"outcome": "ok", "value": _result(trial)}), None
        existing = db.execute("SELECT 1 FROM evaluation_trial_feedback_attempts WHERE service_journal_id=?", (journal_id,)).fetchone()
        if not active and existing is None:
            return _rejected(db, journal, "activity_ended", "The Evaluation procedure has ended."), None
        if frozen is None:
            try:
                input = _feedback_input(db, trial, completion)
            except _CompletionRejected as error:
                return _rejected(db, journal, "invalid_completion", str(error)), None
            db.execute("""INSERT INTO evaluation_trial_completions
                          (submission_id,service_journal_id,completion_blob,feedback_input_blob,admitted_at)
                          VALUES (?,?,?,?,?)""",
                       (submission_id, journal_id, put_json(db, completion), put_json(db, input), finite_time()))
        return None, _attempt(db, journal, trial)["service_journal_id"]


def _feedback_scope(db, journal_id):
    journal, run, evaluation, permission, _ = _procedure_request(db, journal_id, "complete_trial")
    attempt = db.execute("SELECT * FROM evaluation_trial_feedback_attempts WHERE service_journal_id=?", (journal_id,)).fetchone()
    if attempt is None or attempt["submission_id"] != journal["params"]["submission_id"]:
        raise ValueError("Trial feedback requires its original complete_trial attempt.")
    frozen = db.execute("""SELECT c.*,t.participant FROM evaluation_trial_completions c
        JOIN evaluation_trial_submissions t USING(submission_id) WHERE c.submission_id=? AND t.evaluation_run_id=?""",
        (attempt["submission_id"], run["id"])).fetchone()
    if frozen is None or encode(read_json(db, frozen["completion_blob"])) != encode(journal["params"]["completion"]):
        raise ValueError("Feedback attempt differs from its frozen trial completion.")
    grant = evaluation["trials"][frozen["participant"]]
    return journal, run, permission, attempt, frozen, grant


def _feedback_runtime(runtime, permission, grant, input):
    if (runtime.get("function") != grant["feedback"] or runtime.get("input_digest") != request_digest(input)
            or runtime.get("grants") != [] or any(encode(runtime.get(key)) != encode(permission[key])
                                                  for key in ("backend_binding", "backend_description"))):
        raise ValueError("Feedback runtime differs from the fixed TrialGrant, input or backend.")


def _feedback_computation(db, scope):
    journal, run, permission, attempt, frozen, grant = scope
    row = _get_computation(db, attempt["computation_id"])
    pointer = "/spec/trials/" + _escape(frozen["participant"]) + "/feedback"
    if (row["purpose"] != "trial_feedback" or row["cause_key"] != _TRIAL_FEEDBACK_CAUSE + journal["journal_id"]
            or row["cause_journal_id"] != journal["journal_id"] or row["evaluation_run_id"] != run["id"]
            or row["owner_version"] != run["evaluation_version"] or row["function_pointer"] != pointer
            or row["input_blob"] != frozen["feedback_input_blob"]):
        raise ValueError("Feedback computation differs from the exact frozen trial completion.")
    _feedback_runtime(json.loads(row["resolution_json"]), permission, grant, read_json(db, row["input_blob"]))
    return row


def _prepare_feedback(store, journal_id, backend):
    with database(store) as db:
        db.execute("BEGIN")
        scope = _feedback_scope(db, journal_id)
        journal, run, permission, attempt, frozen, grant = scope
        if journal["terminal"] is not None:
            return None
        if attempt["computation_id"] is not None:
            return _feedback_computation(db, scope)["computation_id"]
        input = read_json(db, frozen["feedback_input_blob"])
    if (backend is None or encode(backend.binding(store)) != encode(permission["backend_binding"])
            or encode(backend.describe()) != encode(permission["backend_description"])):
        raise ValueError("Feedback backend differs from the fixed Evaluation runtime.")
    pointer = "/spec/trials/" + _escape(frozen["participant"]) + "/feedback"
    runtime = resolve_function_runtime(store, run["id"], owner_version=run["evaluation_version"], function_pointer=pointer,
                                       input=input, grants=[], backend=backend)
    _feedback_runtime(runtime, permission, grant, input)
    with database(store) as db, transaction(db):
        scope = _feedback_scope(db, journal_id)
        journal, run, _, attempt, _, _ = scope
        if journal["terminal"] is not None:
            return None
        if attempt["computation_id"] is not None:
            return _feedback_computation(db, scope)["computation_id"]
        computation, conflict = _admit_computation(
            db, run["id"], purpose="trial_feedback", owner_version=run["evaluation_version"], function_pointer=pointer,
            cause_key=_TRIAL_FEEDBACK_CAUSE + journal_id, cause_journal_id=journal_id, input=input, resolution=runtime,
        )
        if conflict is None:
            db.execute("UPDATE evaluation_trial_feedback_attempts SET computation_id=? WHERE service_journal_id=?",
                       (computation["computation_id"], journal_id))
    if conflict is not None:
        raise conflict
    return computation["computation_id"]


def _settle(store, journal_id):
    with database(store) as db, transaction(db):
        scope = _feedback_scope(db, journal_id)
        journal, run, _, attempt, frozen, grant = scope
        if journal["terminal"] is not None:
            return journal["terminal"]
        computation = _feedback_computation(db, scope)
        if computation["finished_at"] is None:
            return _save_result(db, journal, error_result("unconfirmed", "feedback_pending", "Trial feedback is still being confirmed."))
        trial = db.execute("SELECT * FROM evaluation_trial_submissions WHERE submission_id=?", (attempt["submission_id"],)).fetchone()
        completion = read_json(db, frozen["completion_blob"])
        result = {"submission_id": trial["submission_id"], "status": completion["status"], "uncertainty": False,
                  "cancel_requested": _result(trial)["cancel_requested"], "measurement_ids": completion["measurement_ids"]}
        succeeded = computation["output_blob"] is not None and computation["error_json"] is None
        if succeeded:
            output = read_json(db, computation["output_blob"])
            succeeded = not _value_issues(output, grant["feedback_schema"], "TrialGrant.feedback")
        if succeeded:
            result["feedback"] = output
        else:
            result["error"] = "Trial feedback could not be produced."
            record_issue(db, "trial_feedback_failed",
                         {"submission_id": trial["submission_id"], "computation_id": computation["computation_id"]},
                         evaluation_run_id=run["id"])
        db.execute("UPDATE evaluation_trial_feedback_attempts SET feedback_succeeded=? WHERE service_journal_id=?",
                   (int(succeeded), journal_id))
        db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id=?",
                   (encode(result), trial["submission_id"]))
        return _save_result(db, journal, {"outcome": "ok", "value": result})


def complete_trial(store, journal_id, *, backend):
    """Freeze original evidence and settle one serial feedback attempt for this request."""
    for _ in range(2):
        result, attempt_journal_id = _stage(store, journal_id)
        if result is not None:
            return result
        computation_id = _prepare_feedback(store, attempt_journal_id, backend)
        if computation_id is not None:
            run_computation(store, computation_id, backend=backend)
        result = _settle(store, attempt_journal_id)
        if attempt_journal_id == journal_id:
            return result
        if result["outcome"] == "unconfirmed":
            break
    return error_result("unconfirmed", "feedback_pending", "An earlier trial feedback attempt is still being reconciled.")



def settle_abandoned_trials(store, run_id, procedure_status, *, at=None):
    """Close trials without a completion, after confirmed procedure exit and cleanup."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        run = get_run(db, run_id)
        actor = get_actor(db, run["procedure_run_id"])
        state = json.loads(actor["state_json"]) if actor["state_json"] is not None else {}
        if (procedure_status not in _EFFECT_END or state.get("status") != procedure_status
                or actor["activity_ended_at"] is None or not _program_inactive(db, actor)):
            raise ValueError("Abandoned trials require confirmed procedure termination.")
        if timestamp < actor["activity_ended_at"]:
            raise ValueError("Abandoned trial settlement cannot precede procedure termination.")
        trials = db.execute(
            """SELECT t.* FROM evaluation_trial_submissions t LEFT JOIN evaluation_trial_completions c USING(submission_id)
               WHERE t.evaluation_run_id=? AND c.submission_id IS NULL AND t.abandoned_at IS NULL
               ORDER BY t.accepted_at,t.submission_id""", (run_id,),
        ).fetchall()
        settled = []
        for trial in trials:
            _saved_identity(db, trial)
            measurements = [_measurement_snapshot(db, row) for row in _linked_measurements(db, trial)]
            if any(item["status"] not in _MEASUREMENT_END or not _effects_settled(db, item) for item in measurements):
                continue
            current = _result(trial)
            cancelled = (procedure_status == "cancelled" or current["cancel_requested"]
                         or any(item["status"] == "cancelled" for item in measurements))
            result = {
                **current, "status": "cancelled" if cancelled else "failed", "uncertainty": False,
                "measurement_ids": [item["measurement_id"] for item in measurements],
                "error": "The Evaluation procedure ended without completing this trial.",
            }
            db.execute("UPDATE evaluation_trial_submissions SET current_result_json=?,abandoned_at=? WHERE submission_id=?",
                       (encode(result), timestamp, trial["submission_id"]))
            settled.append(result)
        return settled


_TEXT = {"type": "string", "minLength": 1}
_IDS = {"type": "array", "items": _TEXT, "uniqueItems": True}
_TRIAL_REQUEST = closed({"submission_id": _TEXT, "candidate": _TEXT, "instance": _TEXT})
_SCORE = {
    **closed({"score_id": _TEXT, "measurement_ids": _IDS, "status": {"enum": ["complete", "incomplete", "failed"]},
              "value": {}, "error": {"type": "string"}}), "required": ["score_id", "measurement_ids", "status"],
}
_COMPLETION = {
    **closed({"status": {"enum": list(_END)}, "measurement_ids": _IDS, "scores": {"type": "array", "items": _SCORE},
              "error": {"type": "string"}}), "required": ["status", "measurement_ids", "scores"],
}
_RESULT = {
    **closed({"submission_id": _TEXT, "status": {"enum": list(_END)}, "uncertainty": {"type": "boolean"},
              "cancel_requested": {"type": "boolean"}, "measurement_ids": _IDS, "feedback": {}, "error": _TEXT}),
    "required": ["submission_id", "status", "uncertainty", "cancel_requested", "measurement_ids"],
}
_POLL = {"type": "array", "items": closed({
    "request": _TRIAL_REQUEST, "principal": closed({"role": {"const": "generator"}, "run_id": _TEXT, "participant": {"type": "string"}}),
    "cancel_requested": {"type": "boolean"},
})}


class TrialProcedureServices:
    """ProcedureServiceGateway handlers using its fixed function backend."""

    def __init__(self, backend):
        self.backend = backend

    def definitions(self):
        return {
            "poll_trial_requests": ProcedureService(closed({}), _POLL, self.poll),
            "complete_trial": ProcedureService(closed({"submission_id": _TEXT, "completion": _COMPLETION}), _RESULT, self.complete),
        }

    def poll(self, store, journal_id, params):
        return poll_trial_requests(store, journal_id)

    def complete(self, store, journal_id, params):
        return complete_trial(store, journal_id, backend=self.backend)
