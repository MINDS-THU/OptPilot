"""Bind measured native work to the original evaluation and participant clocks.

Internal mechanism only. This is not a launch capability. The only allowed
provider still requires its own independent hard-clock qualification and a
gated PID 1. Unsupported combinations must not fall back to an ordinary job.
"""

from ._docker_execution_clock import HARD_STOP_MARGIN_SECONDS, terminal_deadline_evidence
from ._docker_execution_contract import FORMAT, finite_deadline
from ._evaluation_budget_reservations import BudgetAdmissionRejected
from ._evaluation_executions import _prepared
from ._evaluation_store import finite_time, fixed_definition, get_run, json_copy
from ._evaluation_usage_allocations import _linked_scope
from ._evaluation_wall_time import _applied_wall_time_limits
from ._experiment_store import database, encode


def execution_deadline(store, run_id, submission, links, journal_id):
    """Resolve scope from validated owners, never from user-supplied input."""
    with database(store) as db:
        db.execute("BEGIN")
        run = get_run(db, run_id)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        limits = evaluation["budget"]["limits"]
        if not any(item["meter"] == "wall_time_seconds" and item["enforcement"] == "hard" for item in limits):
            return None
        participants, _ = _linked_scope(db, {"execution_id": submission, "cause_journal_id": journal_id,
                                              "links": links}, run_id)
        applied = _applied_wall_time_limits(db, run_id, participants=sorted(participants))
        deadline = next((item["deadline"] for item in applied if item["enforcement"] == "hard"), None)
        if deadline is not None and (len(applied) != 1 or any(
                item["meter"] not in ("wall_time_seconds", "trial_count") for item in limits)):
            raise BudgetAdmissionRejected("Combined wall-time and other execution limits are not qualified.")
        return deadline


def require_window(deadline):
    if finite_time() >= deadline - HARD_STOP_MARGIN_SECONDS:
        raise BudgetAdmissionRejected("The original hard wall-time deadline leaves no time for sandbox cleanup.")


def validate_preparation(prepared, baseline, deadline):
    """Compare all non-clock request fields, including input, versions and image."""
    _prepared(prepared)
    if not prepared["ready"]:
        raise BudgetAdmissionRejected("Hard wall-time preparation was rejected: " + encode(prepared["issues"]))
    request = prepared["request"]
    if (not isinstance(request, dict) or request.get("format") != FORMAT
            or request.get("host_guard") != "pid1-usr1.v1" or not isinstance(request.get("hard_clock"), dict)
            or encode(request.get("hard_deadline")) != encode(deadline)):
        raise BudgetAdmissionRejected("Native request lacks the original guarded hard deadline.")
    original = {key: value for key, value in request.items() if key not in ("hard_clock", "hard_deadline", "host_guard")}
    if encode({**prepared, "request": original}) != encode(baseline):
        raise BudgetAdmissionRejected("Hard preparation changed the original execution.")


def prepare_guarded(backend, prepare, native, baseline, deadline):
    from .docker_execution_backend import DockerExecutionBackend

    require_window(deadline)
    if (type(backend) is not DockerExecutionBackend or not backend.config.get("native_engine_reads")
            or not backend.config.get("hard_wall_time")):
        raise BudgetAdmissionRejected("Hard wall-time requires a qualified native guarded Docker deployment.")
    # Actual Docker prepare checks the private deployment qualification.
    prepared = json_copy(prepare(native, [{"meter": "wall_time_seconds", "enforcement": "hard", "deadline": deadline}]))
    validate_preparation(prepared, baseline, deadline)
    require_window(deadline)
    return prepared


def hard_terminal(execution):
    """Return true for a verified terminal, including a proved refusal to start."""
    state, request = execution["state"], execution["request"]
    if not isinstance(request, dict) or request.get("format") != FORMAT or "hard_deadline" not in request:
        return True
    if state["uncertainty"] or not isinstance(state["native"], dict):
        return False
    native, identity, deadline = state["native"], execution["backend_execution_id"], request["hard_deadline"]
    try:
        if state["status"] == "rejected":
            return (native["reason"] == "deadline_expired" and native["enforcement"] == "hard"
                    and encode(native["deadline"]) == encode(deadline)
                    and finite_deadline(native["observed_at"]) >= deadline - HARD_STOP_MARGIN_SECONDS
                    and native["prevented"] == ("create" if identity is None else "start")
                    and native.get("container_id") == identity)
        stop = terminal_deadline_evidence({"State": native["state"], "RestartCount": native["restart_count"],
                                           "Created": native["created_at"]}, deadline)
        return (bool(identity) and native["image_id"] == request["image_id"]
                and encode(native["hard_stop"]) == encode(stop)
                and (state["status"] != "succeeded" or (stop["on_time"] and native["state"]["ExitCode"] == 0)))
    except (ValueError, TypeError, KeyError):
        return False
