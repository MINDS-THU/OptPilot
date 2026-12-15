"""Fixed wall-time budget windows and confirmed activity evidence."""

from __future__ import annotations

import math

from ._candidate_contract import FORMAT as DUPLEX_DOCKER_FORMAT
from ._evaluation_executions import _read_execution
from ._evaluation_store import IdentityConflict, finite_time, fixed_definition, get_actor, get_run, put_json, read_json
from ._experiment_store import database, transaction


_METER = "wall_time_seconds"
_ENFORCEMENTS = ("hard", "admission")
_PROGRAM_ROLES = {"candidate", "generator", "background"}
_DOCKER_TERMINAL = {"succeeded", "failed", "cancelled"}


class WallTimeStartPending(ValueError):
    """An applicable wall-time limit has no durable or proposed start."""


class WallTimeAdmissionRejected(ValueError):
    """New work cannot satisfy the applicable admission deadlines."""


def _evaluation(db, run_id):
    run = get_run(db, run_id)
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    return run, evaluation


def _start(db, run, evaluation, participant):
    if participant is None:
        return run["admitted_at"]
    if not isinstance(participant, str) or participant not in evaluation["participants"]:
        raise ValueError("Wall-time scope requires a participant declared in the Evaluation.")
    row = db.execute("""SELECT started_at FROM evaluation_wall_time_windows
                        WHERE evaluation_run_id=? AND participant=?""", (run["id"], participant)).fetchone()
    if row is None:
        return None
    start = finite_time(row["started_at"])
    if run["admitted_at"] is None or start < run["admitted_at"]:
        raise ValueError("Participant admission precedes its Evaluation admission.")
    return start


def _limits(evaluation, participant):
    return [item for item in evaluation["budget"]["limits"]
            if item["meter"] == _METER and item.get("participant") == participant]


def _deadlines(limits, start):
    durations = {}
    for item in limits:
        mode = item["enforcement"]
        duration = item["limit"]
        if mode not in durations or duration < durations[mode]:
            durations[mode] = duration
    if start is None:
        return {mode: None for mode in _ENFORCEMENTS if mode in durations}
    deadlines = {}
    for mode in _ENFORCEMENTS:
        if mode in durations:
            try:
                deadline = start + durations[mode]
            except OverflowError as error:
                raise ValueError("Wall-time deadline is outside the finite Unix time range.") from error
            if not math.isfinite(deadline):
                raise ValueError("Wall-time deadline is outside the finite Unix time range.")
            deadlines[mode] = deadline
    return deadlines


def read_wall_time(store, run_id, *, participant=None):
    """Read a scope's persistent admission time and absolute deadlines.

    A missing start means the scope has never been admitted. The coordinator's
    inactivity observation is exposed separately from any actual activity end.
    """
    with database(store) as db:
        db.execute("BEGIN")
        run, evaluation = _evaluation(db, run_id)
        start = _start(db, run, evaluation, participant)
        return {
            "evaluation_run_id": run_id,
            "participant": participant,
            "started_at": start,
            "deadlines": _deadlines(_limits(evaluation, participant), start),
            "evaluation_inactive_observed_at": run["activity_ended_at"],
            "evaluation_sealed_at": run["sealed_at"],
        }


def _guardian_end(db, execution, run_id):
    links = execution["links"]
    programs = [link["id"] for link in links if link["kind"] == "program_run"]
    if {"kind": "evaluation_run", "id": run_id} not in links or len(programs) != 1:
        raise ValueError("Wall-time evidence requires an original program execution in this Evaluation.")
    actor = get_actor(db, programs[0])
    request = execution["request"]
    try:
        start = request["input"]["start"]["payload"]
    except (KeyError, TypeError):
        raise ValueError("Program execution lacks its original startup identity.") from None
    if (actor["evaluation_run_id"] != run_id or actor["managed"] or actor["role"] not in _PROGRAM_ROLES
            or execution["submission_id"] != f"{actor['role']}-program:{actor['run_id']}"
            or not isinstance(request, dict) or request.get("format") != DUPLEX_DOCKER_FORMAT
            or request.get("backend_id") != execution["backend_id"] or not isinstance(start, dict)
            or start.get("type") != "program_started" or start.get("program_run_id") != actor["run_id"]
            or start.get("role") != actor["role"]):
        raise ValueError("Wall-time evidence requires an original Docker program execution in this Evaluation.")
    participant = actor["participant"]
    if participant is None:
        raise ValueError("Program execution evidence requires its admitted participant.")
    state = execution["state"]
    guardian = state["native"].get("guardian") if isinstance(state["native"], dict) else None
    if (not execution["backend_execution_id"] or state["uncertainty"] or state["status"] not in _DOCKER_TERMINAL
            or not isinstance(guardian, dict) or guardian.get("status") != state["status"]
            or request.get("image_id") is None or request["image_id"] != state["native"].get("image_id")
            or guardian.get("uncertainty") is not False or guardian.get("sandbox_empty") is not True
            or guardian.get("started_at") is None or guardian.get("ended_at") is None
            or not isinstance(guardian.get("result"), dict) or type(guardian["result"].get("exit_code")) is not int):
        raise ValueError("The original Docker guardian has no confirmed program end with sandbox cleanup.")
    started = finite_time(guardian["started_at"])
    ended = finite_time(guardian["ended_at"])
    if started < max(actor["admitted_at"], execution["created_at"]) or ended < started:
        raise ValueError("Docker program evidence is outside the original execution's interval.")
    return participant, ended, {
        "source": "docker_guardian",
        "program_run_id": actor["run_id"],
        "backend_id": execution["backend_id"],
        "backend_execution_id": execution["backend_execution_id"],
        "request_digest": execution["request_digest"],
        "started_at": started,
        "status": guardian["status"],
        "exit_code": guardian["result"]["exit_code"],
    }


def _program_end_view(db, row):
    result = dict(row)
    result["evidence"] = read_json(db, result.pop("evidence_blob"))
    return result


def record_wall_time_program_end(store, run_id, execution_id, *, confirmed_at=None):
    """Record a trusted guardian's actual cleanup time and first confirmation.

    Trusted runtime callers record observations after committing the native
    state. One program's evidence does not settle either budget scope.
    """
    timestamp = finite_time(confirmed_at)
    with database(store) as db, transaction(db):
        run, evaluation = _evaluation(db, run_id)
        execution = _read_execution(db, execution_id)
        participant, actual_end, evidence = _guardian_end(db, execution, run_id)
        start = _start(db, run, evaluation, participant)
        if start is None or actual_end < start or timestamp < actual_end:
            raise ValueError("Expected an admitted scope and start <= actual end <= confirmation.")
        old = db.execute("SELECT * FROM evaluation_wall_time_program_ends WHERE execution_id=?", (execution_id,)).fetchone()
        if old is None:
            db.execute("""INSERT INTO evaluation_wall_time_program_ends
                (execution_id,evaluation_run_id,participant,actual_ended_at,confirmed_at,evidence_blob) VALUES (?,?,?,?,?,?)""",
                (execution_id, run_id, participant, actual_end, timestamp, put_json(db, evidence)))
            old = db.execute("SELECT * FROM evaluation_wall_time_program_ends WHERE execution_id=?", (execution_id,)).fetchone()
        result = _program_end_view(db, old)
        if ((result["evaluation_run_id"], result["participant"], result["actual_ended_at"], result["evidence"])
                != (run_id, participant, actual_end, evidence)):
            raise IdentityConflict("Program end is already bound to different actual evidence.")
        return result


def observe_wall_time_program_end(store, run_id, execution):
    """Retain the confirmed physical end of a started duplex Docker program."""
    request = execution["request"]
    state = execution["state"]
    if not isinstance(request, dict) or request.get("format") != DUPLEX_DOCKER_FORMAT:
        return
    native = state["native"]
    guardian = native.get("guardian") if isinstance(native, dict) else None
    if (state["uncertainty"] or state["status"] not in _DOCKER_TERMINAL
            or not isinstance(guardian, dict) or guardian.get("sandbox_empty") is not True
            or guardian.get("started_at") is None or guardian.get("ended_at") is None):
        return
    record_wall_time_program_end(store, run_id, execution["execution_id"], confirmed_at=execution["updated_at"])


def read_wall_time_program_ends(store, run_id, *, participant=None):
    """Read program end evidence for this Evaluation or one participant's scope."""
    with database(store) as db:
        db.execute("BEGIN")
        run, evaluation = _evaluation(db, run_id)
        _start(db, run, evaluation, participant)
        rows = db.execute("""SELECT * FROM evaluation_wall_time_program_ends
            WHERE evaluation_run_id=? AND (? IS NULL OR participant=?)
            ORDER BY actual_ended_at,execution_id""", (run_id, participant, participant))
        return [_program_end_view(db, row) for row in rows]


def _applied_wall_time_limits(db, run_id, *, participants=(), pending_start_at=None):
    """Choose the earliest applicable absolute deadline for each enforcement.

    For first admission, a trusted caller may propose its transaction timestamp
    as the start of a scope that does not yet exist. The caller must record that
    same time atomically if it admits the work. Established starts always win.
    """
    if (not isinstance(participants, (tuple, list))
            or any(not isinstance(name, str) for name in participants)
            or len(set(participants)) != len(participants)):
        raise ValueError("participants must contain distinct Evaluation participant names.")
    run, evaluation = _evaluation(db, run_id)
    proposed = None if pending_start_at is None else finite_time(pending_start_at)
    effective = {}
    for participant in (None, *participants):
        start = _start(db, run, evaluation, participant)
        limits = _limits(evaluation, participant)
        if not limits:
            continue
        if start is None:
            if (proposed is None or run["launch_rejected_at"] is not None
                    or run["activity_ended_at"] is not None or run["sealed_at"] is not None):
                raise WallTimeStartPending("An applicable wall-time scope has not been admitted.")
            if proposed < (run["admitted_at"] if run["admitted_at"] is not None else run["allocated_at"]):
                raise ValueError("Proposed wall-time start precedes its Evaluation.")
            start = proposed
        for mode, deadline in _deadlines(limits, start).items():
            if mode not in effective or deadline < effective[mode]:
                effective[mode] = deadline
    return [
        {"meter": _METER, "enforcement": mode, "deadline": effective[mode]}
        for mode in _ENFORCEMENTS if mode in effective
    ]


def applied_wall_time_limits(store, run_id, *, participants=()):
    """Return fixed AppliedLimits for existing admitted scopes."""
    with database(store) as db:
        db.execute("BEGIN")
        return _applied_wall_time_limits(db, run_id, participants=participants)


def _hard_deadline(db, run_id, participants):
    """Use only existing durable scopes. A measurement must never start a clock."""
    limits = _applied_wall_time_limits(db, run_id, participants=sorted(set(participants)))
    return next((item["deadline"] for item in limits if item["enforcement"] == "hard"), None)


def _require_time_left(db, run_id, participants, *, at=None):
    """Gate a new ledger effect, not reconciliation of the original effect."""
    deadline = _hard_deadline(db, run_id, participants)
    if deadline is not None and finite_time(at) >= deadline:
        raise WallTimeAdmissionRejected("The hard wall-time deadline does not allow new work.")
    return deadline


def require_wall_time_admission(limits, *, at, estimated_seconds=None):
    """Check time deadlines immediately before admitting new work.

    The hard execution deadline still requires backend capability. Admission
    uses the prepared estimate with the actual new-work admission timestamp.
    """
    timestamp = finite_time(at)
    for item in limits:
        if item["meter"] != _METER:
            continue
        deadline = finite_time(item["deadline"])
        mode = item["enforcement"]
        if mode == "hard":
            if timestamp >= deadline:
                raise WallTimeAdmissionRejected("The hard wall-time deadline does not allow new work.")
        elif mode == "admission":
            if estimated_seconds is None:
                raise WallTimeAdmissionRejected("Wall-time admission requires a duration estimate.")
            estimate = finite_time(estimated_seconds)
            if estimate < 0:
                raise ValueError("Estimated wall-time duration cannot be negative.")
            if timestamp > deadline or estimate > deadline - timestamp:
                raise WallTimeAdmissionRejected("The estimated duration exceeds the wall-time admission deadline.")
        else:
            raise ValueError("Unknown wall-time enforcement.")
