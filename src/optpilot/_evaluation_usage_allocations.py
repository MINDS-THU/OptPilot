"""Attribute globally deduplicated observed costs to their Evaluation owners."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

from ._content_identity import request_digest
from ._evaluation_computations import _get_computation
from ._evaluation_executions import _decoded, _number, _owner, _read_execution, _usage
from ._evaluation_requests import _read_request
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run, put_json, read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction


_POINTER = "/spec/budget/allocate"


def _ids(values, label, *, participant=False):
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{label} must contain distinct valid names.")
    values = list(values)
    if any(type(item) is not str or (not item and not participant) for item in values) or len(set(values)) != len(values):
        raise ValueError(f"{label} must contain distinct valid names.")
    return values


def _amount(value):
    _number(value, "Cost amount")
    return Fraction(str(value))


def _decimal(value):
    # Inputs denote finite decimal values. Construct the exact decimal without
    # applying the process's current Decimal context or a binary float sum.
    numerator, denominator = value.numerator, value.denominator
    twos = (denominator & -denominator).bit_length() - 1
    denominator >>= twos
    fives = 0
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    scale = max(twos, fives)
    coefficient = numerator * 2 ** (scale - twos) * 5 ** (scale - fives)
    return Decimal((0, Decimal(coefficient).as_tuple().digits, -scale))


def _raw_usage(db, cost_id):
    row = db.execute("SELECT * FROM evaluation_usage WHERE cost_id=?", (text(cost_id, "cost_id"),)).fetchone()
    if row is None:
        raise ValueError("Cost identity has no confirmed UsageRecord.")
    usage = _decoded(row["usage_json"], "usage")
    _usage(usage)
    if usage["cost_id"] != cost_id or request_digest(usage) != row["content_digest"]:
        raise ValueError("Saved UsageRecord does not match its identity.")
    return row, usage


def _evaluation(db, run_id):
    run = get_run(db, run_id)
    if run["admitted_at"] is None:
        raise ValueError("Usage attribution requires an admitted Evaluation.")
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    return run, evaluation


def _linked_scope(db, reporting, run_id):
    participants, measurements, seen = set(), set(), set()
    pending = [reporting]

    def actor_scope(actor_id):
        actor = get_actor(db, actor_id)
        if actor["evaluation_run_id"] != run_id:
            raise ValueError("Usage actor is outside the reporting Evaluation.")
        if actor["participant"] is not None:
            participants.add(actor["participant"])
        if actor["measurement_id"] is not None:
            measurements.add(actor["measurement_id"])

    while pending:
        execution = pending.pop()
        if execution["execution_id"] in seen:
            continue
        seen.add(execution["execution_id"])
        if execution["cause_journal_id"] is not None:
            journal = _read_request(db, execution["cause_journal_id"])
            if journal["actor_run_id"] is not None:
                actor_scope(journal["actor_run_id"])
        for link in execution["links"]:
            kind, identity = link["kind"], link["id"]
            if kind == "execution":
                pending.append(_read_execution(db, identity))
            elif kind == "program_run":
                actor_scope(identity)
            elif kind == "measurement":
                measurements.add(identity)
            elif kind == "call":
                call = db.execute("SELECT measurement_id FROM evaluation_calls WHERE call_id=?", (identity,)).fetchone()
                measurements.add(call["measurement_id"])

    for identity in measurements:
        row = db.execute("SELECT evaluation_run_id,participant FROM evaluation_measurements WHERE measurement_id=?",
                         (identity,)).fetchone()
        if row is None or row["evaluation_run_id"] != run_id:
            raise ValueError("Usage measurement is outside the reporting Evaluation.")
        participants.add(row["participant"])
    return participants, measurements


def _report(db, run_id, execution_id, usage, participants, measurement_ids):
    reporting = _read_execution(db, execution_id)
    _, owner = _owner(db, reporting["links"], reporting["cause_journal_id"], execution_id)
    if owner != run_id:
        raise ValueError("Usage execution must belong to exactly the requested Evaluation.")
    if not any(encode(item) == encode(usage) for item in reporting["result"]["usage"]):
        raise ValueError("This execution did not report the original UsageRecord.")
    scope = _linked_scope(db, reporting, run_id)
    if scope != (set(participants), set(measurement_ids)):
        raise ValueError("Usage attribution must match the execution's linked participants and measurements.")
    return reporting["backend_description"]["meters"][usage["meter"]]["unit"], reporting["created_at"]


def _allocation(db, run_id, cost_id):
    return db.execute("SELECT * FROM evaluation_usage_allocations WHERE evaluation_run_id=? AND cost_id=?",
                      (run_id, cost_id)).fetchone()


def _shares(value, allocation_input):
    participants = allocation_input["participants"]
    if type(value) is not dict or set(value) - set(participants):
        raise ValueError("Usage allocation must map only linked participants to amounts.")
    if participants and sum((_amount(amount) for amount in value.values()), Fraction(0)) != _amount(allocation_input["amount"]):
        raise ValueError("Usage allocations must sum exactly to the confirmed amount.")
    return value


def _view(db, row):
    _, usage = _raw_usage(db, row["cost_id"])
    allocation_input = read_json(db, row["input_blob"])
    if (allocation_input["cost_id"] != usage["cost_id"] or allocation_input["meter"] != usage["meter"]
            or allocation_input["meter"] != row["meter"] or encode(allocation_input["amount"]) != encode(usage["amount"])):
        raise ValueError("Saved usage allocation differs from its original UsageRecord.")
    result = dict(row)
    raw = result.pop("shares_json")
    shares = None if raw is None else _decoded(raw, "usage shares")
    if shares is not None:
        _shares(shares, allocation_input)
    return {**result, "input": allocation_input, "shares": shares}


def _conflict(db, run_id, cost_id, reason, attempted):
    issue_id = record_issue(db, "usage_allocation_conflict", {"cost_id": cost_id, "attempted": attempted, "reason": reason},
                            evaluation_run_id=run_id)
    return IdentityConflict(reason, issue_id=issue_id)


def attribute_usage(store, run_id, cost_id, *, execution_id, participants, measurement_ids=(), at=None):
    """Freeze the confirmed scope after the coordinator finalizes its execution links."""
    participants = _ids(participants, "participants", participant=True)
    measurement_ids = _ids(measurement_ids, "measurement_ids")
    timestamp = finite_time(at)
    conflict = None
    with database(store) as db, transaction(db):
        run, evaluation = _evaluation(db, run_id)
        original, usage = _raw_usage(db, cost_id)
        if usage["meter"] in ("wall_time_seconds", "trial_count"):
            raise ValueError("Built-in usage meters are accounted for by the Evaluation ledger.")
        if any(name not in evaluation["participants"] for name in participants):
            raise ValueError("Usage allocation concerns an undeclared participant.")
        allocation_input = {"cost_id": cost_id, "meter": usage["meter"], "amount": usage["amount"],
                            "participants": participants, "measurement_ids": measurement_ids}
        saved = db.execute("SELECT * FROM evaluation_usage_allocations WHERE cost_id=?", (cost_id,)).fetchone()
        same_owner_and_scope = False
        if saved is not None:
            result = _view(db, saved)
            original_input = result["input"]
            same_owner_and_scope = (saved["evaluation_run_id"] == run_id
                                    and set(original_input["participants"]) == set(participants)
                                    and set(original_input["measurement_ids"]) == set(measurement_ids))
            if same_owner_and_scope and execution_id == saved["reporting_execution_id"]:
                # The original reporting execution may gain links later. Its
                # saved per-cost input is the source for an exact replay.
                return result
        unit, execution_created_at = _report(db, run_id, execution_id, usage, participants, measurement_ids)
        if saved is not None:
            if saved["evaluation_run_id"] != run_id:
                reason = "Cost attribution is already bound to another Evaluation."
            elif not same_owner_and_scope:
                reason = "Cost attribution is already bound to its original scope."
            elif saved["unit"] != unit:
                reason = "Cost attribution is already bound to its original unit."
            else:
                return result
            evidence = {"reporting_execution_id": execution_id, "unit": unit, "input": allocation_input}
            conflict = _conflict(db, run_id, cost_id, reason, evidence)
        else:
            if timestamp < max(run["admitted_at"], original["recorded_at"], execution_created_at):
                raise ValueError("Cost attribution precedes the confirmed UsageRecord.")
            previous = db.execute("""SELECT unit FROM evaluation_usage_allocations
                                    WHERE evaluation_run_id=? AND meter=? LIMIT 1""",
                                  (run_id, usage["meter"])).fetchone()
            if previous is not None and previous["unit"] != unit:
                raise ValueError("This Evaluation already uses a different unit for the same meter.")
            if not participants:
                shares = {}
            elif len(participants) == 1:
                shares = {participants[0]: usage["amount"]}
            else:
                shares = None
            db.execute(
                """INSERT INTO evaluation_usage_allocations
                   (cost_id,evaluation_run_id,reporting_execution_id,meter,unit,input_blob,attributed_at,shares_json,allocated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (cost_id, run_id, execution_id, usage["meter"], unit, put_json(db, allocation_input), timestamp,
                 None if shares is None else encode(shares), None if shares is None else timestamp),
            )
            result = _view(db, _allocation(db, run_id, cost_id))
    if conflict is not None:
        raise conflict
    return result


def _cause_prefix(run_id, cost_id):
    return "usage-allocation:" + request_digest([text(run_id, "run_id"), text(cost_id, "cost_id")]) + ":"


def usage_allocation_cause(run_id, cost_id, attempt):
    """Return the replayable cause key of an actual-usage allocation attempt."""
    return _cause_prefix(run_id, cost_id) + text(attempt, "attempt")


def settle_usage_allocation(store, run_id, cost_id, *, computation_id, at=None):
    """Settle a split only with the original input and successful fixed allocation function."""
    text(computation_id, "computation_id")
    timestamp = finite_time(at)
    conflict = None
    with database(store) as db, transaction(db):
        run, evaluation = _evaluation(db, run_id)
        row = _allocation(db, run_id, cost_id)
        if row is None:
            raise ValueError("Allocation requires original confirmed cost attribution.")
        original = _view(db, row)
        if len(original["input"]["participants"]) < 2 or "allocate" not in evaluation["budget"]:
            raise ValueError("A shared cost requires a fixed Evaluation allocation function.")
        if original["computation_id"] == computation_id:
            return original
        proof = _get_computation(db, computation_id)
        prefix = _cause_prefix(run_id, cost_id)
        if (proof["purpose"] != "usage_allocation" or proof["evaluation_run_id"] != run_id
                or proof["owner_version"] != run["evaluation_version"] or proof["function_pointer"] != _POINTER
                or proof["cause_journal_id"] is not None or not proof["cause_key"].startswith(prefix)
                or len(proof["cause_key"]) == len(prefix) or proof["input_blob"] != row["input_blob"]):
            raise ValueError("Allocation computation does not match the exact frozen CostAllocationInput.")
        if (proof["finished_at"] is None or proof["error_json"] is not None or proof["output_blob"] is None):
            raise ValueError("Allocation requires a confirmed successful computation.")
        if not row["attributed_at"] <= proof["finished_at"] <= timestamp:
            raise ValueError("Allocation completion must follow cost attribution and precede settlement.")
        shares = _shares(read_json(db, proof["output_blob"]), original["input"])
        if original["computation_id"] is not None:
            conflict = _conflict(db, run_id, cost_id, "Cost split is already frozen.", computation_id)
        else:
            db.execute("""UPDATE evaluation_usage_allocations SET shares_json=?,computation_id=?,allocated_at=?
                          WHERE evaluation_run_id=? AND cost_id=?""",
                       (encode(shares), computation_id, timestamp, run_id, cost_id))
            original = _view(db, _allocation(db, run_id, cost_id))
    if conflict is not None:
        raise conflict
    return original


def read_usage_allocation(store, run_id, cost_id):
    """Read the attributed actual cost, its frozen inputs, and any confirmed split."""
    with database(store) as db:
        db.execute("BEGIN")
        row = _allocation(db, run_id, cost_id)
        if row is None:
            raise ValueError("Unknown attributed cost.")
        return _view(db, row)


def usage_total(store, run_id, meter, *, participant=None):
    """Sum attributed increments only and expose pending participant splits separately."""
    with database(store) as db:
        db.execute("BEGIN")
        _, evaluation = _evaluation(db, run_id)
        if participant is not None and (type(participant) is not str or participant not in evaluation["participants"]):
            raise ValueError("Usage total needs a declared participant.")
        rows = db.execute("""SELECT * FROM evaluation_usage_allocations
                             WHERE evaluation_run_id=? AND meter=? ORDER BY cost_id""", (run_id, meter))
        amount, unit, pending = Fraction(0), None, []
        for row in rows:
            saved = _view(db, row)
            unit = row["unit"]
            if participant is None:
                amount += _amount(saved["input"]["amount"])
            elif participant in saved["input"]["participants"]:
                if saved["shares"] is None:
                    pending.append(saved["cost_id"])
                else:
                    amount += _amount(saved["shares"].get(participant, 0))
        return {"amount": _decimal(amount), "unit": unit, "pending_cost_ids": pending}
