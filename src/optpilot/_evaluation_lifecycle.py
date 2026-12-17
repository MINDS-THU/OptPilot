"""Trusted, durable Candidate closure and Evaluation observation/seal gates.

These APIs dispatch nothing. The executor must authorize service requests and
perform actual cancellation, revocation, result retrieval and system cleanup.
Activity end is a coordinator observation made after the guards pass, not a
physical timestamp inferred from a process exit or a ledger updated_at field.
Sealing is a separate write-once confirmation; it never starts missing scores.
"""

from __future__ import annotations

import json

from ._evaluation_executions import _ExecutionValidationCache, _links, _read_execution
from ._evaluation_execution_deadlines import hard_terminal
from ._evaluation_requests import _read_request, _reconcile_request
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run,
    read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction
from .evaluation_ledger import _candidate_view, _view


_TERMINAL = ("succeeded", "failed", "cancelled", "rejected")
_MEASUREMENT_TERMINAL = ("completed", "failed", "cancelled", "unsupported")
_OK = {"outcome": "ok", "value": None}


def _candidate(db, identity):
    row = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (text(identity, "candidate_run_id"),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown Candidate run {identity!r}.")
    return row


def _after(timestamp, *times):
    if any(value is not None and timestamp < value for value in times):
        raise ValueError("Lifecycle observation cannot precede its recorded prerequisites.")


def _refresh(db, run_id, timestamp):
    from ._evaluation_results import _refresh_report_if_supported

    _refresh_report_if_supported(db, run_id, at=timestamp)


def _begin(db, candidate, timestamp):
    if candidate["close_requested_at"] is None:
        run = get_run(db, candidate["evaluation_run_id"])
        if run["sealed_at"] is not None or run["activity_ended_at"] is not None:
            raise ValueError("Cannot request new Candidate cleanup after Evaluation activity end.")
        _after(timestamp, candidate["created_at"], run["admitted_at"])
        db.execute("UPDATE evaluation_candidate_runs SET close_requested_at=? WHERE id=?", (timestamp, candidate["id"]))


def request_candidate_close(store, service_journal_id, *, at=None):
    """Acknowledge the original procedure close_candidate request exactly once.

    Params are ``{"candidate_run_id": id}``. Return the Candidate view; the
    service journal stores the immutable ``ok/null`` acknowledgement separately
    from actual closure. This trusted entry point assumes dispatcher permission
    checks. Replaying its protected receipt bypasses later lifecycle fences.
    """
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        journal = _read_request(db, service_journal_id)
        if journal["channel"] != "service" or journal["method"] != "close_candidate":
            raise ValueError("Expected a procedure close_candidate service request.")
        if not isinstance(journal["params"], dict) or set(journal["params"]) != {"candidate_run_id"}:
            raise ValueError("close_candidate params require exactly candidate_run_id.")
        candidate = _candidate(db, journal["params"]["candidate_run_id"])
        run = get_run(db, journal["evaluation_run_id"])
        actor = get_actor(db, journal["actor_run_id"])
        if (candidate["evaluation_run_id"] != run["id"] or actor["run_id"] != run["procedure_run_id"]
            or actor["evaluation_run_id"] != run["id"] or actor["role"] != "procedure" or actor["managed"]):
            raise ValueError("Only this Evaluation's admitted procedure may close its Candidate run.")
        marker = journal["progress"].get("candidate_close")
        if marker is not None:
            if marker != {"candidate_run_id": candidate["id"]} or journal["terminal"] != _OK:
                raise ValueError("Invalid protected Candidate-close receipt.")
            return _candidate_view(db, candidate)
        if journal["terminal"] is not None:
            issue = record_issue(db, "candidate_close_identity_conflict", {
                "journal_id": service_journal_id, "terminal": journal["terminal"],
                "reason": "Terminal request has no Candidate-close receipt.",
            }, evaluation_run_id=run["id"])
            conflict = IdentityConflict("Terminal close request lacks its protected Candidate-close receipt.", issue_id=issue)
        else:
            if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None or actor["activity_ended_at"] is not None:
                raise ValueError("A new close_candidate request requires an active admitted procedure.")
            _after(timestamp, journal["accepted_at"], candidate["created_at"], candidate["close_requested_at"])
            _, conflict = _reconcile_request(db, service_journal_id, _OK, at=timestamp)
            if conflict is None:
                _begin(db, candidate, timestamp)
                progress = {**journal["progress"], "candidate_close": {"candidate_run_id": candidate["id"]}}
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), service_journal_id))
        result = _candidate_view(db, _candidate(db, candidate["id"]))
    if conflict is not None:
        raise conflict
    return result


def begin_candidate_close(store, candidate_run_id, *, at=None):
    """Request trusted executor cleanup, including after procedure termination."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _candidate(db, candidate_run_id)
        _begin(db, row, timestamp)
        return _candidate_view(db, _candidate(db, candidate_run_id))


def _program_inactive(db, actor, *, validation_cache=None):
    """Recheck current execution facts, not just an earlier activity-end flag."""
    if actor["managed"]:
        return actor["activity_ended_at"] is not None
    state = None if actor["state_json"] is None else json.loads(actor["state_json"])
    if not state or state["status"] not in _TERMINAL or state["uncertainty"]:
        return False
    if not state["execution_ids"]:
        from ._evaluation_budget_reservations import _candidate_no_dispatch_proof

        return _candidate_no_dispatch_proof(db, actor) is not None
    for identity in state["execution_ids"]:
        execution = _read_execution(db, identity, validation_cache=validation_cache)
        if {"kind": "program_run", "id": actor["run_id"]} not in execution["links"]:
            return False
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            return False
    return actor["activity_ended_at"] is not None


def finish_candidate_close(store, candidate_run_id, *, at=None):
    """Confirm closure after context admission and control/program activity stop.

    Managed ValueBindings have no process to terminate. Existing business calls
    and their executions remain independently tracked and do not prevent this
    Candidate closure. Pending or active control and preparing/running
    measurements do prevent closure, including during context preparation.
    """
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        candidate = _candidate(db, candidate_run_id)
        if candidate["closed_at"] is not None:
            return _candidate_view(db, candidate)
        if candidate["close_requested_at"] is None:
            raise ValueError("Candidate closure must first be requested.")
        times = [candidate["close_requested_at"]]
        for row in db.execute("SELECT * FROM evaluation_measurements WHERE candidate_run_id=?", (candidate_run_id,)):
            if row["status"] in ("preparing", "running"):
                raise ValueError("Candidate still has a measurement admitting context or work.")
            times.append(row["updated_at"])
        actors = db.execute("SELECT * FROM evaluation_actors WHERE candidate_run_id=?", (candidate_run_id,)).fetchall()
        for actor in actors:
            for assignment in db.execute("SELECT * FROM evaluation_control_assignments WHERE actor_run_id=?", (actor["run_id"],)):
                if assignment["active"] or assignment["pending_journal_id"] is not None:
                    raise ValueError("Candidate control revocation is not confirmed.")
                if assignment["confirmed_boundary_json"] is not None:
                    times.append(json.loads(assignment["confirmed_boundary_json"])["wall_time"])
            if not actor["managed"] and not _program_inactive(db, actor):
                raise ValueError("Candidate program termination is not confirmed.")
            times.extend([actor["admitted_at"], actor["activity_ended_at"]])
            if not actor["managed"]:
                times.extend(_read_execution(db, identity)["updated_at"] for identity in json.loads(actor["state_json"])["execution_ids"])
        _after(timestamp, *times)
        db.execute("UPDATE evaluation_candidate_runs SET closed_at=? WHERE id=?", (timestamp, candidate_run_id))
        db.execute("UPDATE evaluation_actors SET activity_ended_at=COALESCE(activity_ended_at,?) WHERE candidate_run_id=? AND managed=1",
                   (timestamp, candidate_run_id))
        _refresh(db, candidate["evaluation_run_id"], timestamp)
        return _candidate_view(db, _candidate(db, candidate_run_id))


def _blockers(db, run_id, *, settled):
    # Callers hold BEGIN or BEGIN IMMEDIATE throughout this synchronous audit.
    # No cache survives the stack, including failed audits, so commit/rebegin
    # cannot reuse successful checks even when total_changes is unchanged.
    cache = _ExecutionValidationCache(db) if db.in_transaction else None
    try:
        return _blockers_in_snapshot(db, run_id, settled=settled, validation_cache=cache)
    finally:
        if cache is not None:
            cache.close()


def _blockers_in_snapshot(db, run_id, *, settled, validation_cache):
    from ._evaluation_measurements import _execution_use_rows

    run = get_run(db, run_id)
    blockers, times = [], [run["allocated_at"], run["admitted_at"]]

    def block(path, message):
        blockers.append({"path": path, "message": message})

    if run["admitted_at"] is None or run["procedure_run_id"] is None:
        block("evaluation", "Evaluation was not admitted; launch rejection is a separate fact.")
    for actor in db.execute("SELECT * FROM evaluation_actors WHERE evaluation_run_id=?", (run_id,)):
        if not _program_inactive(db, actor, validation_cache=validation_cache):
            block("actors/" + actor["run_id"], "Program/managed actor activity is not confirmed ended.")
        times.extend([actor["admitted_at"], actor["activity_ended_at"]])
    for candidate in db.execute("SELECT * FROM evaluation_candidate_runs WHERE evaluation_run_id=?", (run_id,)):
        if candidate["closed_at"] is None:
            block("candidates/" + candidate["id"], "Candidate closure is not confirmed.")
        times.extend([candidate["created_at"], candidate["close_requested_at"], candidate["closed_at"]])
    for measurement in db.execute("SELECT * FROM evaluation_measurements WHERE evaluation_run_id=?", (run_id,)):
        if measurement["status"] not in _MEASUREMENT_TERMINAL:
            block("measurements/" + measurement["measurement_id"], "Measurement is not terminal.")
        elif measurement["start_json"] is not None and measurement["end_json"] is None:
            block("measurements/" + measurement["measurement_id"], "Started measurement lacks its confirmed end boundary.")
        times.append(measurement["updated_at"])
        for saved in _execution_use_rows(db, measurement["measurement_id"]):
            index, use = saved["ordinal"], json.loads(saved["use_json"])
            if "end" not in use:
                block(f"measurements/{measurement['measurement_id']}/execution_use/{index}",
                      "Recorded execution use remains open; an actual end observation is required.")
            times.extend([use["start"]["wall_time"], use.get("end", {}).get("wall_time")])
        for assignment in db.execute("SELECT * FROM evaluation_control_assignments WHERE measurement_id=?", (measurement["measurement_id"],)):
            if assignment["active"] or assignment["pending_journal_id"] is not None:
                block("controls/" + assignment["assignment_id"], "Control is active or its change remains unconfirmed.")
            if assignment["confirmed_boundary_json"] is not None:
                times.append(json.loads(assignment["confirmed_boundary_json"])["wall_time"])
        for call in db.execute("SELECT * FROM evaluation_calls WHERE measurement_id=?", (measurement["measurement_id"],)):
            state = json.loads(call["state_json"])
            if state["status"] not in _TERMINAL or state["uncertainty"] or state["uncertain_about"]:
                block("calls/" + call["call_id"], "Business call effects are active or uncertain.")
            elif settled and state["result_status"] == "pending":
                block("calls/" + call["call_id"], "Business call result acquisition is pending.")
            times.append(call["updated_at"])
    for trial in db.execute(
        """SELECT t.submission_id,t.accepted_at,t.abandoned_at,t.current_result_json,c.admitted_at AS completion_admitted_at
           FROM evaluation_trial_submissions AS t LEFT JOIN evaluation_trial_completions AS c USING(submission_id)
           WHERE t.evaluation_run_id=?""", (run_id,),
    ):
        if ((trial["completion_admitted_at"] is None and trial["abandoned_at"] is None)
                or json.loads(trial["current_result_json"])["status"] in ("accepted", "running")):
            block("trials/" + trial["submission_id"], "An admitted trial still requires confirmed completion.")
        times.extend([trial["accepted_at"], trial["completion_admitted_at"], trial["abandoned_at"]])
    for attempt in db.execute(
        """SELECT a.service_journal_id FROM evaluation_trial_feedback_attempts AS a
           JOIN evaluation_trial_submissions AS t USING(submission_id)
           WHERE t.evaluation_run_id=? AND a.feedback_succeeded IS NULL""", (run_id,),
    ):
        block("trial_feedback/" + attempt["service_journal_id"], "Admitted trial feedback remains unconfirmed.")
    for row in db.execute("SELECT execution_id FROM evaluation_executions"):
        execution = _read_execution(db, row[0], validation_cache=validation_cache)
        _, owners = _links(db, execution["links"])
        if execution["cause_journal_id"]:
            owner = _read_request(db, execution["cause_journal_id"])["evaluation_run_id"]
            if owner is not None:
                owners.add(owner)
        if run_id not in owners:
            continue
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            block("executions/" + row[0], "Backend execution activity is active or uncertain.")
        elif not hard_terminal(execution):
            block("executions/" + row[0], "Native hard deadline stop or proven refusal is unconfirmed.")
        elif settled and (execution["result"] is None or execution["result"]["status"] == "pending"):
            block("executions/" + row[0], "Backend result acquisition is pending.")
        times.append(execution["updated_at"])
    for reservation in db.execute(
        """SELECT reservation_id,execution_id,plan_blob,held_at,staged_at,closing_blob,closed_at
           FROM evaluation_budget_reservations WHERE evaluation_run_id=?""", (run_id,),
    ):
        times.extend([reservation["held_at"], reservation["staged_at"], reservation["closed_at"]])
        if reservation["closed_at"] is not None:
            if settled:
                read_json(db, reservation["closing_blob"])
            continue
        path = "budget_reservations/" + reservation["reservation_id"]
        if settled:
            block(path, "Budget reservation awaits confirmed preparation rejection or final metering.")
        elif reservation["execution_id"] is None:
            # Ending activity would prevent a ready preparation from staging its original execution.
            block(path, "Budget reservation preparation is unresolved.")
        elif any(scope["participant"] is not None for scope in read_json(db, reservation["plan_blob"])["scopes"]):
            # A reserved participant meter can still need Budget.allocate, including for a cost
            # that was first attributed to another reporting execution.
            block(path, "Participant budget reservation awaits final usage allocation and settlement.")
    for table, key in (("computations", "computation_id"), ("scores", "score_id"), ("reports", "revision")):
        for row in db.execute(f"SELECT * FROM evaluation_{table} WHERE evaluation_run_id=?", (run_id,)):
            if row["finished_at"] is None:
                block(f"{table}/{row[key]}", "Admitted computation/score/report work is unfinished.")
            times.append(row["finished_at"])
    if run["report_revision"] < 1:
        block("reports", "No saved final report snapshot exists.")
    for connection in db.execute("SELECT * FROM evaluation_connections WHERE evaluation_run_id=?", (run_id,)):
        path = "connections/" + connection["connection_id"]
        environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
        if connection["disconnected_at"] is None:
            block(path, "Connection disconnection is not confirmed.")
        if environment["mode"] == "create" and connection["termination_confirmed_at"] is None:
            block(path, "Owned created-system termination is not confirmed.")
        times.extend([connection["opened_at"], connection["disconnected_at"], connection["termination_confirmed_at"]])
        system = db.execute("SELECT boundary_json FROM evaluation_systems WHERE system_id=?", (connection["system_id"],)).fetchone()
        times.append(json.loads(system[0])["wall_time"])
    for issue in db.execute("SELECT * FROM evaluation_evidence_issues WHERE evaluation_run_id=? AND kind='poll_gap'", (run_id,)):
        # The wire gap cannot prove that only business events were lost. There
        # is no published recovery/coverage receipt that can clear this fact.
        read_json(db, issue["evidence_blob"])
        block("issues/" + issue["issue_id"], "Poll gap leaves control/effect completeness unknown; reconciliation is required before sealing.")
    for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=?", (run_id,)):
        journal = _read_request(db, row[0])
        path, terminal = "requests/" + row[0], journal["terminal"]
        times.extend([journal["accepted_at"], journal["terminal_at"]])
        if terminal is None:
            block(path, "Request outcome remains unconfirmed; recover its original identity.")
            continue
        if journal["channel"] != "adapter":
            continue
        method, progress = journal["method"], journal["progress"]
        if terminal["outcome"] in ("rejected", "unsupported"):
            continue
        if method == "close" and journal["params"].get("action") == "terminate":
            target = db.execute("SELECT termination_confirmed_at FROM evaluation_connections WHERE connection_id=?",
                                (journal["connection_id"],)).fetchone()
            if target is None or target[0] is None:
                block(path, "Requested system termination is not confirmed; disconnection alone cannot settle its effects.")
        # A failed method can still concern work subsequently confirmed through
        # the original call/control/connection. Those owner facts above remain
        # authoritative; the frozen method failure is never rewritten.
        if terminal["outcome"] == "failed":
            applied = ((method in ("submit_call", "cancel_call") and "call_reconciliation" in progress)
                       or (method == "set_access" and "control_change" in progress)
                       or (method == "close" and journal["connection_id"] is not None))
            if method in ("open", "set_access", "submit_call", "cancel_call", "close", "advance", "extension") and not applied:
                block(path, "Failed effect-producing request does not confirm absence or completion of effects.")
        if terminal["outcome"] == "ok":
            receipt = {"poll": "record_ingestion", "set_access": "control_change",
                       "submit_call": "call_reconciliation", "inspect_call": "call_reconciliation",
                       "cancel_call": "call_reconciliation"}.get(method)
            if receipt is not None and receipt not in progress:
                block(path, "Successful reply has not been applied to its owning ledger.")
        if method == "open" and "value" in terminal and db.execute("SELECT 1 FROM evaluation_connections WHERE open_journal_id=?", (row[0],)).fetchone() is None:
            block(path, "Confirmed open value has not been registered for cleanup.")
        if method == "advance":
            from ._evaluation_advances import _validated_system_advance

            try:
                receipt = _validated_system_advance(db, journal)
                times.append(receipt["confirmed_at"])
            except (ValueError, TypeError, KeyError) as error:
                block(path, "Advance effects are not confirmed by their original callback receipt: " + str(error))
        elif method == "extension":
            block(path, "This lifecycle gate cannot confirm cleanup of extension effects.")
    return blockers, times


def evaluation_close_blockers(store, run_id):
    """Return concrete path/message blockers in one read snapshot, without IO."""
    with database(store) as db:
        db.execute("BEGIN")
        return _blockers(db, run_id, settled=True)[0]


def _runner_close_blockers(store, run_id):
    """Return a known actor blocker, otherwise perform the full closure audit.

    A running coordinator needs a nonempty blocking fact before its next step,
    not the complete diagnostic set. Recheck current actor/execution evidence
    in one snapshot; an earlier activity-end flag alone never proves inactivity.
    The public query and lifecycle write paths always perform the full audit.
    """
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, run_id)
        for actor in db.execute("SELECT * FROM evaluation_actors WHERE evaluation_run_id=?", (run_id,)):
            if not _program_inactive(db, actor):
                return [{"path": "actors/" + actor["run_id"],
                         "message": "Program/managed actor activity is not confirmed ended."}]
        return _blockers(db, run_id, settled=True)[0]


def _require_clear(blockers):
    if blockers:
        raise ValueError("Evaluation lifecycle is not ready: " + "; ".join(
            f"{item['path']}: {item['message']}" for item in blockers
        ))


def record_evaluation_activity_end(store, run_id, *, at=None):
    """Record the first coordinator observation of confirmed inactive activity.

    Data retrieval and metering that requires no new allocation may remain
    pending. All admitted computations/reports and physical/system cleanup
    must already be complete. The dispatcher must fence new organizational
    work once this fact is present.
    """
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        run = get_run(db, run_id)
        if run["activity_ended_at"] is not None:
            return _view(run)
        blockers, times = _blockers(db, run_id, settled=False)
        _require_clear(blockers)
        _after(timestamp, *times)
        db.execute("UPDATE evaluation_runs SET activity_ended_at=? WHERE id=?", (timestamp, run_id))
        return _view(get_run(db, run_id))


def seal_evaluation(store, run_id, *, at=None):
    """Confirm complete cleanup/data/report settlement after activity observation.

    No overall success status is inferred. Failed/incomplete but settled results
    are valid facts; pending acquisition and uncertain physical effects block
    sealing. Exact replay preserves both original timestamps.
    """
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        run = get_run(db, run_id)
        if run["sealed_at"] is not None:
            return _view(run)
        if run["activity_ended_at"] is None:
            raise ValueError("Record Evaluation activity end before sealing.")
        blockers, times = _blockers(db, run_id, settled=True)
        _require_clear(blockers)
        _after(timestamp, run["activity_ended_at"], *times)
        db.execute("UPDATE evaluation_runs SET sealed_at=? WHERE id=?", (timestamp, run_id))
        return _view(get_run(db, run_id))
