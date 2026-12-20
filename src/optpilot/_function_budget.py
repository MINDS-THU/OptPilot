"""Cumulative budget admission and final metering for a fixed FunctionRef."""

from ._content_identity import request_digest
from ._evaluation_budget_reservations import (
    BudgetAdmissionRejected, _limits, find_budget_reservation, reject_budget_preparation,
    reserve_execution_budget, settle_execution_budget, stage_budget_submission,
)
from ._evaluation_executions import _prepared, _usage, _value, prepare_execution, update_execution
from ._evaluation_store import fixed_definition, get_run, json_copy
from ._evaluation_usage_allocations import _linked_scope, attribute_usage
from ._experiment_store import database, encode


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_BUILT_IN = {"wall_time_seconds", "trial_count"}


def has_cumulative_meter(description):
    return bool(set(description["meters"]) - _BUILT_IN)


def reserve(store, computation, resolution, submission, native, links, backend):
    description = resolution["backend_description"]
    if not has_cumulative_meter(description):
        return None
    run_id = computation["evaluation_run_id"]
    with database(store) as db:
        db.execute("BEGIN")
        run = get_run(db, run_id)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        if not any(limit["meter"] in description["meters"] and limit["meter"] not in _BUILT_IN
                   for limit in evaluation["budget"]["limits"]):
            return None
        participants, measurements = _linked_scope(db, {
            "execution_id": submission, "cause_journal_id": computation["cause_journal_id"], "links": links,
        }, run_id)
        limits = _limits(evaluation, description, participants)
    if not callable(getattr(backend, "budget_usage", None)):
        raise BudgetAdmissionRejected("The FunctionRef backend cannot confirm final budget usage.")
    if len(participants) > 1:
        raise BudgetAdmissionRejected("Shared FunctionRef budget allocation is unsupported.")
    if "wall_time_admission" in resolution:
        raise BudgetAdmissionRejected("Combined FunctionRef wall-time and cumulative admission is unsupported.")
    baseline = resolution["prepared"]
    grants = {meter: baseline["estimates"][meter] for meter, mode, _ in limits
              if mode == "hard" and meter in baseline["estimates"]}
    return reserve_execution_budget(store, run_id, reservation_id="function-budget:" + request_digest([
        description["backend_id"], submission]), submission_id=submission, backend_description=description,
        input=native, prepared=baseline, participants=sorted(participants), measurement_ids=sorted(measurements), hard_grants=grants)


def prepare(store, computation, resolution, submission, native, links, backend, prepare_function):
    """Create one execution only after both preparation checks and the capacity hold."""
    hold = reserve(store, computation, resolution, submission, native, links, backend)
    if hold is not None:
        if hold["closing"] is not None:
            raise BudgetAdmissionRejected("The original limited FunctionRef preparation was rejected.")
        limited = json_copy(prepare_function(native, hold["plan"]["applied_limits"]))
        _prepared(limited)
        if limited["ready"]:
            issues = []
            if limited["versions"] != hold["input"]["prepared"]["versions"]:
                issues.append("Limited FunctionRef preparation changed fixed backend versions.")
            try:
                _value(limited["request"], resolution["backend_description"]["request_schema"], "Limited FunctionRef request")
                # The native Docker contract includes the original program/input.
                original_request = hold["input"]["prepared"]["request"]
                if (isinstance(original_request, dict) and original_request.get("input") == native
                        and encode(limited["request"].get("input")) != encode(native)):
                    raise ValueError("Limited FunctionRef preparation changed the native input.")
            except (AttributeError, TypeError, ValueError):
                issues.append("Limited FunctionRef preparation produced an invalid native request.")
            if issues:
                limited = {"ready": False, "issues": issues, "estimates": limited["estimates"], "versions": limited["versions"]}
        if not limited["ready"]:
            reject_budget_preparation(store, hold["reservation_id"], prepared=limited)
            raise BudgetAdmissionRejected("The limited FunctionRef preparation was rejected.")
    else:
        limited = resolution["prepared"]
    execution = prepare_execution(store, submission_id=submission, backend_binding=resolution["backend_binding"],
        backend_description=resolution["backend_description"], input=native, prepared=limited, links=links,
        cause_journal_id=computation["cause_journal_id"])
    stage(store, hold, execution)
    return execution


def stage(store, hold, execution):
    if hold is not None:
        stage_budget_submission(store, hold["reservation_id"], execution_id=execution["execution_id"],
                                applied_limits=hold["plan"]["applied_limits"])


def settle(store, execution, backend):
    if (not has_cumulative_meter(execution["backend_description"])
            or execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]):
        return
    hold = find_budget_reservation(store, execution["backend_id"], execution["submission_id"])
    if hold is None or hold["closed_at"] is not None:
        return
    if backend is None:
        return
    if hold["execution_id"] != execution["execution_id"]:
        raise ValueError("Final FunctionRef metering requires the original staged execution.")
    if encode(execution["backend_description"]) != encode(backend.describe()) or encode(execution["backend_binding"]) != encode(backend.binding(store)):
        raise ValueError("Final FunctionRef metering requires the original fixed provider.")
    try:
        usage = json_copy(backend.budget_usage(execution["submission_id"], execution["backend_execution_id"]))
    except (OSError, TimeoutError):
        return
    if usage is None:
        return
    if not isinstance(usage, list):
        raise ValueError("Final FunctionRef metering must be a list of usage records.")
    # Attribute all constrained meters, and validate that final metering never
    # omits an increment already acquired by the business result path.
    with database(store) as db:
        run = get_run(db, hold["evaluation_run_id"])
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    meters = {limit["meter"] for limit in evaluation["budget"]["limits"]
              if limit["meter"] not in _BUILT_IN and limit["meter"] in execution["backend_description"]["meters"]}
    bills = {}
    for cost in usage:
        _usage(cost)
        if cost["meter"] not in execution["backend_description"]["meters"]:
            raise ValueError("Final FunctionRef metering reports an unregistered meter.")
        if cost["meter"] not in meters:
            continue
        if cost["cost_id"] in bills and encode(bills[cost["cost_id"]]) != encode(cost):
            raise ValueError("Final FunctionRef metering reports conflicting costs.")
        bills[cost["cost_id"]] = cost
    if any(encode(bills.get(cost["cost_id"])) != encode(cost) for cost in execution["result"]["usage"] if cost["meter"] in meters):
        raise ValueError("Final FunctionRef metering disagrees with confirmed usage.")
    if bills:
        execution = update_execution(store, execution["execution_id"], result={**execution["result"], "usage": list(bills.values())})
    scope = hold["input"]
    for cost in bills:
        attribute_usage(store, hold["evaluation_run_id"], cost, execution_id=execution["execution_id"],
                        participants=scope["participants"], measurement_ids=scope["measurement_ids"])
    reserved = {scope["meter"] for scope in hold["plan"]["scopes"]}
    settle_execution_budget(store, hold["reservation_id"], final_cost_ids=[key for key, bill in bills.items() if bill["meter"] in reserved],
        metering_evidence={"complete": True, "execution_id": execution["execution_id"], "method": "budget_usage",
                           "backend_execution_id": execution["backend_execution_id"], "confirmed_cost_ids": sorted(bills)})
