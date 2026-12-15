"""Frozen score inputs and saved report revisions for the trusted executor.

Source callbacks read authorized evidence inside the admission transaction;
they are not authored compute functions. This module never executes a function,
starts a measurement, or queries a backend. Reports use direct Candidates or
the organizer's saved Candidate selections.
"""

from __future__ import annotations

import json
import math
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_computations import _get_computation
from ._evaluation_measurements import _execution_use_rows, _get_measurement
from ._evaluation_records import _boundary, _shape, _value_issues
from ._evaluation_requests import _read_request, _reconcile_request
from ._evaluation_sources import _attach_record_ids, _selected_source_records, _source_evidence
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run,
    json_copy, put_json, read_json, record_issue, text,
)
from ._evaluation_wall_time import _hard_deadline
from ._experiment_store import database, encode, transaction


_TERMINAL = ("completed", "failed", "cancelled", "unsupported")


class ScoreRejected(ValueError):
    """A score precondition rejection saved under its original service ID."""

    def __init__(self, journal_id, result):
        super().__init__(result["error"]["message"])
        self.journal_id = journal_id
        self.result = result


def _conflict(db, run_id, original, attempted, reason):
    issue = record_issue(db, "result_identity_conflict",
                         {"reason": reason, "original": original, "attempted": attempted},
                         evaluation_run_id=run_id)
    return IdentityConflict(reason, issue_id=issue)


def _score(db, score_id):
    row = db.execute("SELECT * FROM evaluation_scores WHERE score_id=?", (text(score_id, "score_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown score {score_id!r}.")
    result = dict(row)
    result["measurement_ids"] = json.loads(result.pop("measurement_ids_json"))
    result["input"] = read_json(db, result["frozen_input_blob"])
    raw = result.pop("result_json")
    result["result"] = None if raw is None else json.loads(raw)
    request = _read_request(db, result["service_journal_id"])
    marker = request["progress"].get("score_admission", {})
    if (request["evaluation_run_id"] != result["evaluation_run_id"]
            or request["params"] != {"measurement_ids": result["measurement_ids"]}
            or marker.get("score_id") != score_id or marker.get("input_blob") != result["frozen_input_blob"]):
        raise ValueError("Score identity/input does not match its protected admission record.")
    if result["result"] is not None:
        _score_result(result["result"], result)
        if encode(request["terminal"]) != encode({"outcome": "ok", "value": result["result"]}):
            raise ValueError("Score result does not match its frozen service reply.")
    return result


def read_score(store, score_id):
    with database(store) as db:
        db.execute("BEGIN")
        return _score(db, score_id)


def _measurement(db, measurement_id):
    row = _get_measurement(db, measurement_id)
    value = dict(row)
    for field in ("start", "end", "condition_records", "record_ids", "issues"):
        raw = value.pop(field + "_json")
        value[field] = None if raw is None else json.loads(raw)
    value.pop("execution_use_json")
    value["execution_use"] = [json.loads(use["use_json"]) for use in _execution_use_rows(db, measurement_id)]
    return value


def _service_result(db, request, result, timestamp):
    """Atomically bind a score-owned terminal reply without invoking dispatch."""
    _, conflict = _reconcile_request(db, request["journal_id"], result, at=timestamp)
    return conflict


def _reject(db, request, code, message, timestamp):
    result = {"outcome": "rejected", "error": {"code": code, "message": message, "details": None}}
    conflict = _service_result(db, request, result, timestamp)
    return conflict or ScoreRejected(request["journal_id"], result)


def _score_task(db, instance):
    instance_spec = fixed_definition(db, instance, "TaskInstance")["spec"]
    return instance_spec["task"], fixed_definition(db, instance_spec["task"], "Task")["spec"]


def _source_snapshot(db, measurement, context, declarations, resolve_sources):
    snapshot = json_copy(resolve_sources(db, json_copy(measurement), json_copy(context)))
    _shape(snapshot, ("sources", "evidence"), label="score source snapshot")
    sources, evidence = snapshot["sources"], snapshot["evidence"]
    selected = _selected_source_records(db, measurement, context, declarations, sources, slot="score")
    missing = _source_evidence(sources, declarations, evidence, selected)
    # Input, proof, metadata and any immediate incomplete result commit together.
    # Supersession never removes evidence used by an earlier admitted input.
    return ({"sources": sources, "context": context}, {"measurement_id": measurement["measurement_id"],
                                                       **evidence, "missing_error": missing}, selected)


def admit_score(store, service_journal_id, *, resolve_sources, at=None):
    """Freeze ordered samples once; exact service retries never read new data.

    ``resolve_sources(db, measurement, context)`` returns ``sources`` and an
    ``evidence`` object containing distinct record_ids, gap source aliases,
    alias-to-error strings, and optional authorized resource resolution data.
    Source gaps mean missing record completeness, not incomplete business values.
    A missing:error source saves an incomplete result without computation.
    """
    timestamp, failure = finite_time(at), None
    with database(store) as db, transaction(db):
        request = _read_request(db, service_journal_id)
        if request["channel"] != "service" or request["method"] != "score":
            raise ValueError("Score admission requires a journaled Core score request.")
        actor = get_actor(db, request["actor_run_id"])
        if actor["role"] != "procedure" or actor["managed"]:
            raise ValueError("Only an unmanaged procedure may request score.")
        existing = db.execute("SELECT score_id FROM evaluation_scores WHERE service_journal_id=?", (service_journal_id,)).fetchone()
        if existing is not None:
            return _score(db, existing["score_id"])
        if request["terminal"] is not None:
            if request["terminal"]["outcome"] == "rejected":
                raise ScoreRejected(service_journal_id, request["terminal"])
            raise ValueError("This score request already has a terminal result without an admitted score.")
        run = get_run(db, request["evaluation_run_id"])
        if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
            raise ValueError("New score admission requires an admitted, unsealed Evaluation whose activity has not ended.")
        if timestamp < max(request["accepted_at"], run["admitted_at"]):
            raise ValueError("Score admission cannot precede request acceptance or Evaluation admission.")
        params = request["params"]
        try:
            _shape(params, ("measurement_ids",), label="score params")
        except ValueError as error:
            failure = _reject(db, request, "invalid_arguments", str(error), timestamp)
        ids = params.get("measurement_ids")
        if failure is None and (not isinstance(ids, list) or not ids or any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids)):
            failure = _reject(db, request, "invalid_arguments", "score requires nonempty, nonduplicate measurement_ids.", timestamp)
        measurements = []
        if failure is None:
            try:
                measurements = [_measurement(db, identity) for identity in ids]
            except ValueError as error:
                failure = _reject(db, request, "invalid_arguments", str(error), timestamp)
        if failure is None and any(value["evaluation_run_id"] != request["evaluation_run_id"] for value in measurements):
            failure = _reject(db, request, "forbidden", "Score measurements must belong to the requesting Evaluation.", timestamp)
        if failure is None and any(value["status"] not in _TERMINAL for value in measurements):
            failure = _reject(db, request, "measurement_not_closed", "Score measurements must be terminal.", timestamp)
        if failure is None and any(value["start"] is None or value["end"] is None for value in measurements):
            failure = _reject(db, request, "no_measurement_interval", "Score measurements must have sealed start and end.", timestamp)
        if failure is None and len({(value["candidate_version"], value["task_instance_version"]) for value in measurements}) != 1:
            failure = _reject(db, request, "invalid_arguments", "Score samples require one Candidate and Task Instance.", timestamp)
        if failure is None:
            deadline = _hard_deadline(db, run["id"], [item["participant"] for item in measurements])
            if deadline is not None and finite_time(at) >= deadline:
                failure = _reject(db, request, "budget_exhausted", "The hard wall-time deadline prevents score admission.", finite_time(at))
        if failure is None:
            first = measurements[0]
            _, task = _score_task(db, first["task_instance_version"])
            samples, evidence, attachments = [], [], []
            for measurement in measurements:
                system = db.execute("SELECT last_position,boundary_json FROM evaluation_systems WHERE system_id=?",
                                    (measurement["system_id"],)).fetchone()
                known = json.loads(system["boundary_json"])
                _boundary(known)
                if timestamp < max(known["wall_time"], measurement["updated_at"]):
                    raise ValueError("Score admission cannot precede recorded measurement or evidence prerequisites.")
                boundary = {"position": system["last_position"], "wall_time": timestamp, "system_time": None}
                _boundary(boundary)
                if boundary["position"] < measurement["end"]["position"] or timestamp < measurement["end"]["wall_time"]:
                    raise ValueError("Score read_at cannot precede the sealed measurement end.")
                context = {"measurement_id": measurement["measurement_id"],
                           "measurement_start": measurement["start"], "measurement_end": measurement["end"],
                           "read_at": boundary, "interval": {"start": measurement["start"], "end": measurement["end"]}}
                sample, proof, records = _source_snapshot(db, measurement, context, task["score"]["sources"], resolve_sources)
                samples.append(sample)
                evidence.append(proof)
                attachments.append((measurement["measurement_id"], records))
                # Reads can cross D. Never attach partial record sets or
                # supersede an earlier score on this rejected attempt.
                if deadline is not None and finite_time(at) >= deadline:
                    failure = _reject(db, request, "budget_exhausted", "The hard wall-time deadline passed while reading score inputs.", finite_time(at))
                    break
        if failure is None:
            for identity, records in attachments:
                _attach_record_ids(db, identity, records)
            score_id = "score-" + uuid4().hex
            owner = request["evaluation_run_id"]
            order = db.execute("SELECT COALESCE(MAX(accepted_order),0)+1 FROM evaluation_scores WHERE evaluation_run_id=?", (owner,)).fetchone()[0]
            participant = first["participant"] if all(value["purpose"] == "final" and value["participant"] == first["participant"] for value in measurements) else None
            input_blob = put_json(db, {"samples": samples})
            db.execute("""INSERT INTO evaluation_scores
                (score_id,evaluation_run_id,service_journal_id,accepted_order,task_instance_version,
                 candidate_version,measurement_ids_json,frozen_input_blob,report_participant,accepted_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (score_id, owner, service_journal_id, order,
                first["task_instance_version"], first["candidate_version"], encode(ids), input_blob, participant, timestamp))
            if participant is not None:
                previous = db.execute("""SELECT score_id,measurement_ids_json FROM evaluation_scores
                    WHERE evaluation_run_id=? AND report_participant=? AND task_instance_version=?
                    AND superseded_by_score_id IS NULL AND score_id<>?""",
                    (owner, participant, first["task_instance_version"], score_id)).fetchall()
                for old in previous:
                    if set(json.loads(old["measurement_ids_json"])) & set(ids):
                        db.execute("UPDATE evaluation_scores SET superseded_by_score_id=? WHERE score_id=?", (score_id, old["score_id"]))
            marker = {"score_id": score_id, "input_blob": input_blob, "samples": evidence}
            progress = {**request["progress"], "score_admission": marker}
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), service_journal_id))
            if any(sample["missing_error"] for sample in evidence):
                result = {"score_id": score_id, "measurement_ids": ids, "status": "incomplete",
                          "error": "Required score sources are unavailable; compute was not invoked."}
                db.execute("UPDATE evaluation_scores SET result_json=?,finished_at=? WHERE score_id=?", (encode(result), timestamp, score_id))
                failure = _service_result(db, request, {"outcome": "ok", "value": result}, timestamp)
            record = _score(db, score_id)
            if failure is None:
                _refresh_report_if_supported(db, owner, at=timestamp)
    if failure is not None:
        raise failure
    return record


def _computation(db, computation_id, *, owner, pointer, run_id, input_blob, purpose, journal_id=None):
    row = _get_computation(db, computation_id)
    if (row["owner_version"] != owner or row["function_pointer"] != pointer
            or row["evaluation_run_id"] != run_id or row["input_blob"] != input_blob or row["purpose"] != purpose
            or (journal_id is not None and row["cause_journal_id"] != journal_id)):
        raise ValueError("Computation does not match the fixed function, owner and exact frozen input.")
    if row["finished_at"] is None:
        raise ValueError("Computation must have a frozen observed output or error before result completion.")
    return row


def _interpretation_error(value, interpretation):
    """Check numeric JSON Pointer targets without coercing arbitrary integers."""
    for pointer in (*interpretation["objectives"], *interpretation["constraints"]):
        target = value
        for escaped in (() if pointer == "" else pointer[1:].split("/")):
            token = escaped.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and token in target:
                target = target[token]
            elif (isinstance(target, list) and token.isascii() and token.isdigit()
                  and (token == "0" or not token.startswith("0"))
                  and len(token) <= len(str(len(target))) and int(token) < len(target)):
                target = target[int(token)]
            else:
                return f"Score.interpretation pointer {pointer!r} does not resolve."
        # Python integers are finite regardless of float conversion range.
        if (isinstance(target, bool) or not isinstance(target, (int, float))
                or (isinstance(target, float) and not math.isfinite(target))):
            return f"Score.interpretation pointer {pointer!r} must resolve to a finite number."
    return None


def _computation_result(db, computation, value, *, value_key, schema, error_key="error", interpretation=None):
    if computation["output_blob"] is not None:
        output = read_json(db, computation["output_blob"])
        if value_key not in value and error_key in value and (
            _value_issues(output, schema, "computation output")
            or (interpretation is not None and _interpretation_error(output, interpretation))
        ):
            return  # Retained raw output proves schema/interpretation failure.
        if value_key not in value or encode(value[value_key]) != encode(output):
            raise ValueError("Result must agree with the computation's frozen raw output.")
    elif error_key not in value or value_key in value:
        raise ValueError("A failed computation requires a failure result without a value.")
    else:
        error = json.loads(computation["error_json"])
        message = error if isinstance(error, str) else error.get("message") if isinstance(error, dict) else None
        message = message if isinstance(message, str) else encode(error)
        if value[error_key] != message:
            raise ValueError("Result error must agree with the computation's frozen error.")


def _score_result(value, score):
    value = json_copy(value)
    _shape(value, ("score_id", "measurement_ids", "status"), ("value", "error"), "ScoreResult")
    if value["score_id"] != score["score_id"] or value["measurement_ids"] != score["measurement_ids"]:
        raise ValueError("ScoreResult must retain score_id and ordered measurement_ids.")
    status = value["status"]
    if status not in ("complete", "incomplete", "failed"):
        raise ValueError("Invalid ScoreResult status.")
    if status == "complete" and ("value" not in value or "error" in value):
        raise ValueError("Complete ScoreResult requires value and forbids error.")
    if status != "complete" and ("error" not in value or not isinstance(value["error"], str)):
        raise ValueError("Incomplete/failed ScoreResult requires a string error.")
    if status == "failed" and "value" in value:
        raise ValueError("Failed ScoreResult forbids value.")
    return value


def finish_score(store, score_id, result, *, computation_id=None, at=None):
    """Freeze the score and original MethodResult together, retaining failures."""
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        score = _score(db, score_id)
        result = _score_result(result, score)
        task_version, task = _score_task(db, score["task_instance_version"])
        if "value" in result:
            issues = _value_issues(result["value"], task["score"]["schema"], "ScoreResult.value")
            error = ("Score compute returned a value outside Task.score.schema: " + issues[0]["message"]
                     if issues else _interpretation_error(result["value"], task["score"]["interpretation"]))
            if error is not None:
                result = {"score_id": score_id, "measurement_ids": score["measurement_ids"], "status": "failed",
                          "error": error}
        request = _read_request(db, score["service_journal_id"])
        evidence = request["progress"]["score_admission"]["samples"]
        if result["status"] == "complete" and any(item["gaps"] for item in evidence):
            result = {**result, "status": "incomplete", "error": "Confirmed record gaps remain in score sources."}
        if score["result"] is not None:
            if encode(score["result"]) != encode(result) or (computation_id is not None and score["computation_id"] != computation_id):
                conflict = _conflict(db, score["evaluation_run_id"], score, {"result": result, "computation_id": computation_id},
                                     "Score result and computation are already frozen.")
        else:
            if timestamp < score["accepted_at"]:
                raise ValueError("Score completion cannot precede admission.")
            computation = _computation(db, computation_id, owner=task_version, pointer="/spec/score/compute",
                                       run_id=score["evaluation_run_id"], input_blob=score["frozen_input_blob"],
                                       purpose="score", journal_id=score["service_journal_id"])
            if timestamp < computation["finished_at"]:
                raise ValueError("Score completion cannot precede its computation result.")
            _computation_result(db, computation, result, value_key="value", schema=task["score"]["schema"],
                                interpretation=task["score"]["interpretation"])
            if computation["error_json"] is not None and result["status"] != "failed":
                raise ValueError("Computation failure requires failed ScoreResult.")
            if result["status"] == "incomplete" and not any(item["gaps"] for item in evidence):
                raise ValueError("Incomplete computed score requires frozen record gap evidence.")
            conflict = _service_result(db, request, {"outcome": "ok", "value": result}, timestamp)
            if conflict is None:
                db.execute("UPDATE evaluation_scores SET result_json=?,finished_at=?,computation_id=? WHERE score_id=?",
                           (encode(result), timestamp, computation_id, score_id))
                _refresh_report_if_supported(db, score["evaluation_run_id"], at=timestamp)
        record = _score(db, score_id)
    if conflict is not None:
        raise conflict
    return record


def _report(db, run_id, revision):
    row = db.execute("SELECT * FROM evaluation_reports WHERE evaluation_run_id=? AND revision=?", (run_id, revision)).fetchone()
    if row is None:
        raise ValueError("Unknown report revision.")
    result = dict(row)
    result["rows"] = read_json(db, result["rows_blob"])
    if request_digest(result["rows"]) != result["rows_digest"]:
        raise ValueError("Report rows digest does not match the frozen input.")
    raw = result.pop("result_json")
    result["result"] = None if raw is None else json.loads(raw)
    if raw is not None and (not isinstance(result["result"], dict)
                            or encode(result["result"].get("rows")) != encode(result["rows"])):
        raise ValueError("Saved ReportResult does not match its frozen rows.")
    return result


def read_report(store, evaluation_run_id, *, revision=None):
    """Read one revision, or the latest completed revision; never recompute."""
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, evaluation_run_id)
        if revision is None:
            row = db.execute("SELECT MAX(revision) FROM evaluation_reports WHERE evaluation_run_id=? AND result_json IS NOT NULL",
                             (evaluation_run_id,)).fetchone()
            if row[0] is None:
                return None
            revision = row[0]
        elif type(revision) is not int or revision <= 0:
            raise ValueError("Report revision must be a positive integer.")
        return _report(db, evaluation_run_id, revision)


def _unmeasured_status(db, run):
    if run["procedure_run_id"] is None:
        return "running"
    actor = get_actor(db, run["procedure_run_id"])
    if actor["state_json"] is None:
        return "running"
    state = json.loads(actor["state_json"])
    if state.get("uncertainty") is not False:
        return "running"
    return {"succeeded": "missing", "failed": "failed", "rejected": "failed", "cancelled": "cancelled"}.get(state.get("status"), "running")


def _rows(db, run, evaluation):
    from ._evaluation_candidate_selection import _selected_candidates

    rows, seen = [], set()
    unmeasured_status = _unmeasured_status(db, run)
    for assignment in evaluation["assignments"]:
        participant = assignment["participant"]
        candidate = evaluation["participants"][participant]
        direct = fixed_definition(db, candidate, ("Candidate", "CandidateGenerator"))["kind"] == "Candidate"
        candidates = [candidate] if direct else _selected_candidates(db, run["id"], participant)
        for instance in assignment["instances"]:
            if (participant, instance) in seen:
                continue
            seen.add((participant, instance))
            measurements = db.execute("""SELECT * FROM evaluation_measurements WHERE evaluation_run_id=?
                AND participant=? AND task_instance_version=? AND purpose='final' ORDER BY rowid""",
                (run["id"], participant, instance)).fetchall()
            current = db.execute("""SELECT * FROM evaluation_scores WHERE evaluation_run_id=?
                AND report_participant=? AND task_instance_version=? AND superseded_by_score_id IS NULL ORDER BY accepted_order""",
                (run["id"], participant, instance)).fetchall()
            scores = [json.loads(score["result_json"]) for score in current if score["result_json"] is not None]
            ids = [measurement["measurement_id"] for measurement in measurements]
            if any(value["status"] not in _TERMINAL for value in measurements) or any(value["result_json"] is None for value in current):
                status = "running"
            elif not measurements:
                status = unmeasured_status
            else:
                reasons = {value["status"] for value in measurements}
                status = next((reason for reason in ("failed", "cancelled", "unsupported") if reason in reasons), None)
                if status is None:
                    covered = [identity for score in scores for identity in score["measurement_ids"]]
                    if any(score["status"] == "failed" for score in scores):
                        status = "failed"
                    elif any(score["status"] == "incomplete" for score in scores) or set(covered) != set(ids) or len(covered) != len(set(covered)):
                        status = "incomplete"
                    else:
                        status = "complete"
            rows.append({"participant": participant, "instance": instance, "candidates": candidates,
                         "measurement_ids": ids, "scores": scores, "status": status})
    return rows


def trigger_report(store, evaluation_run_id, *, at=None):
    """Freeze complete Assignment rows, reusing the latest unchanged snapshot."""
    with database(store) as db, transaction(db):
        return _trigger_report(db, evaluation_run_id, at=at)


def _trigger_report(db, evaluation_run_id, *, at):
    """Freeze rows in the owning state writer's existing transaction."""
    timestamp = finite_time(at)
    run = get_run(db, evaluation_run_id)
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    rows = _rows(db, run, evaluation)
    if run["report_revision"]:
        latest = _report(db, evaluation_run_id, run["report_revision"])
        if encode(latest["rows"]) == encode(rows):
            return latest
    if timestamp < run["allocated_at"]:
        raise ValueError("Report trigger cannot precede Evaluation allocation.")
    revision = run["report_revision"] + 1
    complete = "aggregate" not in evaluation["report"]
    db.execute("""INSERT INTO evaluation_reports
        (evaluation_run_id,revision,rows_blob,rows_digest,result_json,triggered_at,finished_at)
        VALUES (?,?,?,?,?,?,?)""", (evaluation_run_id, revision, put_json(db, rows), request_digest(rows),
        encode({"rows": rows}) if complete else None, timestamp, timestamp if complete else None))
    db.execute("UPDATE evaluation_runs SET report_revision=? WHERE id=?", (revision, evaluation_run_id))
    return _report(db, evaluation_run_id, revision)


def _refresh_report_if_supported(db, evaluation_run_id, *, at):
    """Refresh the protected snapshot inside the owning transaction."""
    return _trigger_report(db, evaluation_run_id, at=at)


def finish_report(store, evaluation_run_id, revision, result, *, computation_id=None, at=None):
    """Complete one frozen aggregate snapshot without replacing newer reports."""
    if type(revision) is not int or revision <= 0:
        raise ValueError("Report revision must be a positive integer.")
    timestamp, conflict = finite_time(at), None
    result = json_copy(result)
    _shape(result, ("rows",), ("aggregate", "error"), "ReportResult")
    with database(store) as db, transaction(db):
        run = get_run(db, evaluation_run_id)
        report = _report(db, evaluation_run_id, revision)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        if encode(result["rows"]) != encode(report["rows"]):
            raise ValueError("ReportResult must retain the exact frozen rows.")
        if "aggregate" not in evaluation["report"]:
            if set(result) != {"rows"}:
                raise ValueError("This Evaluation has no aggregate function.")
        elif ("aggregate" in result) == ("error" in result) or ("error" in result and not isinstance(result["error"], str)):
            raise ValueError("Aggregate ReportResult requires exactly one aggregate value or string error.")
        if "aggregate" in result:
            issues = _value_issues(result["aggregate"], evaluation["report"]["schema"], "ReportResult.aggregate")
            if issues:
                result = {"rows": report["rows"], "error": "Aggregate returned a value outside ReportDefinition.schema: " + issues[0]["message"]}
        if report["result"] is not None:
            if encode(report["result"]) != encode(result) or (computation_id is not None and computation_id != report["aggregate_computation_id"]):
                conflict = _conflict(db, evaluation_run_id, report, {"result": result, "computation_id": computation_id},
                                     "Report result and computation are already frozen.")
        else:
            if timestamp < report["triggered_at"]:
                raise ValueError("Report completion cannot precede its trigger.")
            computation = _computation(db, computation_id, owner=run["evaluation_version"], pointer="/spec/report/aggregate",
                                       run_id=evaluation_run_id, input_blob=report["rows_blob"], purpose="aggregate")
            if timestamp < computation["finished_at"]:
                raise ValueError("Report completion cannot precede its computation result.")
            _computation_result(db, computation, result, value_key="aggregate", schema=evaluation["report"]["schema"])
            db.execute("UPDATE evaluation_reports SET result_json=?,finished_at=?,aggregate_computation_id=? WHERE evaluation_run_id=? AND revision=?",
                       (encode(result), timestamp, computation_id, evaluation_run_id, revision))
        record = _report(db, evaluation_run_id, revision)
    if conflict is not None:
        raise conflict
    return record
