"""Atomic cumulative budget holds for the trusted execution coordinator."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
import json

from ._content_identity import request_digest
from ._docker_execution_contract import EXECUTION_COUNT_METER
from ._evaluation_computations import _get_computation
from ._evaluation_executions import _description, _links, _owner, _prepared, _read_execution, _value, _TERMINAL
from ._evaluation_requests import _read_request
from ._evaluation_store import IdentityConflict, finite_time, fixed_definition, get_actor, get_run, json_copy, put_json, read_json, record_issue, text
from ._evaluation_usage_allocations import _POINTER, _allocation, _amount, _evaluation, _ids, _linked_scope, _shares, _view
from ._experiment_store import database, encode, transaction


_BUILT_INS = {"trial_count", "wall_time_seconds"}


class BudgetAdmissionRejected(ValueError):
    """There is insufficient proven cumulative capacity for new work."""


def budget_allocation_input(reservation_id, meter, estimate, *, participants, measurement_ids=()):
    """Construct the fixed allocation input for one shared admission estimate."""
    if not isinstance(meter, str) or meter in _BUILT_INS:
        raise ValueError("An estimate split requires a cumulative meter name.")
    participants = _ids(participants, "participants", participant=True)
    if len(participants) < 2:
        raise ValueError("An estimate split requires at least two participants.")
    measurement_ids = _ids(measurement_ids, "measurement_ids")
    _amount(estimate)
    cost_id = "reserve-usage:" + request_digest([text(reservation_id, "reservation_id"), meter])
    return {"cost_id": cost_id, "meter": meter, "amount": estimate,
            "participants": participants, "measurement_ids": measurement_ids}


def budget_allocation_cause(run_id, reservation_id, meter):
    """Bind the estimate calculation to its proposed reservation and meter."""
    return "budget-estimate:" + request_digest([text(run_id, "run_id"), text(reservation_id, "reservation_id"), meter])


def _reservation(db, reservation_id):
    row = db.execute("SELECT * FROM evaluation_budget_reservations WHERE reservation_id=?",
                     (text(reservation_id, "reservation_id"),)).fetchone()
    if row is None:
        raise ValueError("Unknown budget reservation.")
    return row


def _view_reservation(db, row):
    value = dict(row)
    value["input"] = read_json(db, row["input_blob"])
    value["plan"] = read_json(db, row["plan_blob"])
    value["closing"] = None if row["closing_blob"] is None else read_json(db, row["closing_blob"])
    return value


def read_budget_reservation(store, reservation_id):
    """Read the fixed preparation inputs, held scopes, and settlement."""
    with database(store) as db:
        db.execute("BEGIN")
        return _view_reservation(db, _reservation(db, reservation_id))


def find_budget_reservation(store, backend_id, submission_id):
    with database(store) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM evaluation_budget_reservations WHERE backend_id=? AND submission_id=?",
                         (backend_id, submission_id)).fetchone()
        return None if row is None else _view_reservation(db, row)


def _limits(evaluation, description, participants):
    limits = {}
    for item in evaluation["budget"]["limits"]:
        meter, mode, participant = item["meter"], item["enforcement"], item.get("participant")
        if meter in _BUILT_INS or (participant is not None and participant not in participants):
            continue
        if meter not in description["meters"]:
            continue  # This backend does not declare consumption of this meter.
        if mode not in description["meters"][meter]["enforcement"]:
            raise BudgetAdmissionRejected(f"The backend cannot enforce {mode} for {meter!r}.")
        key = meter, mode, participant
        if key not in limits or _amount(item["limit"]) < _amount(limits[key]):
            limits[key] = item["limit"]
    return limits


def _estimate_split(db, run, reservation_id, meter, nominal, request, at):
    computation_id = request["allocation_computations"].get(meter)
    if computation_id is None:
        raise BudgetAdmissionRejected(f"A shared admission estimate for {meter!r} needs its confirmed allocation.")
    allocation_input = budget_allocation_input(reservation_id, meter, nominal, participants=request["participants"],
                                               measurement_ids=request["measurement_ids"])
    proof = _get_computation(db, computation_id)
    if (proof["purpose"] != "budget_estimate_allocation" or proof["evaluation_run_id"] != run["id"]
            or proof["owner_version"] != run["evaluation_version"] or proof["function_pointer"] != _POINTER
            or proof["cause_journal_id"] is not None or proof["cause_key"] != budget_allocation_cause(run["id"], reservation_id, meter)
            or encode(read_json(db, proof["input_blob"])) != encode(allocation_input)
            or proof["finished_at"] is None or proof["finished_at"] > at
            or proof["error_json"] is not None or proof["output_blob"] is None):
        raise BudgetAdmissionRejected("The estimate computation does not confirm the exact CostAllocationInput.")
    return _shares(read_json(db, proof["output_blob"]), allocation_input)


def _scope_amounts(db, run, evaluation, reservation_id, limits, request, timestamp):
    participants = request["participants"]
    meters = request["backend_description"]["meters"]
    estimates = request["prepared"]["estimates"]
    if any(meter not in meters and meter != "wall_time_seconds" for meter in estimates):
        raise ValueError("Budget estimates contain an unregistered meter.")
    hard_meters = {meter for meter, mode, _ in limits if mode == "hard"}
    if set(request["hard_grants"]) != hard_meters:
        raise BudgetAdmissionRejected("Each applicable hard meter requires one explicit exclusive grant.")
    shared_estimate_meters = {meter for meter, mode, name in limits
                              if len(participants) > 1 and mode == "admission" and name is not None}
    if set(request["allocation_computations"]) - shared_estimate_meters:
        raise ValueError("Estimate allocation evidence does not match a limited shared admission meter.")
    if len(participants) > 1 and any(name is not None for _, _, name in limits) and "allocate" not in evaluation["budget"]:
        raise BudgetAdmissionRejected("Shared participant limits need a fixed Evaluation allocation function.")
    scopes, applied = [], []
    for meter, mode in sorted({(meter, mode) for meter, mode, _ in limits}):
        source = request["hard_grants"] if mode == "hard" else estimates
        if meter not in source:
            raise BudgetAdmissionRejected(f"An admission estimate for {meter!r} is unavailable.")
        nominal = source[meter]
        split = None
        if mode == "admission" and meter in shared_estimate_meters:
            split = _estimate_split(db, run, reservation_id, meter, nominal, request, timestamp)
        applied.append({"meter": meter, "enforcement": mode, "limit": nominal})
        names = (None, *participants)
        for participant in names:
            if (meter, mode, participant) not in limits:
                continue
            # A shared hard grant must fit in every limited participant scope.
            # A split for one estimate cannot bound the eventual actual shares.
            amount = nominal if split is None or participant is None else split.get(participant, 0)
            scopes.append({"meter": meter, "unit": meters[meter]["unit"], "enforcement": mode,
                           "participant": participant, "held": amount, "cap": limits[meter, mode, participant]})
    return {"applied_limits": applied, "scopes": scopes}


def _known_usage(db, run_id, meters):
    """Require scope on all observed costs for the requested budget meters."""
    if not meters:
        return []
    rows = db.execute("""SELECT DISTINCT e.execution_id FROM evaluation_executions e,
                         json_each(e.result_json, '$.usage') u
                         WHERE json_extract(u.value, '$.meter') IN (SELECT value FROM json_each(?))""",
                      (encode(sorted(meters)),)).fetchall()
    known = {}
    for row in rows:
        execution = _read_execution(db, row["execution_id"])
        # Read the complete owner set, including a potential shared execution.
        _, owners = _links(db, execution["links"], execution_id=execution["execution_id"])
        if execution["cause_journal_id"] is not None:
            journal = _read_request(db, execution["cause_journal_id"])
            if journal["evaluation_run_id"] is not None:
                owners.add(journal["evaluation_run_id"])
        if run_id not in owners:
            continue
        for usage in execution["result"]["usage"]:
            if usage["meter"] not in meters:
                continue
            if owners != {run_id}:
                raise BudgetAdmissionRejected(f"Cost {usage['cost_id']!r} needs its confirmed Evaluation attribution.")
            cost_id = usage["cost_id"]
            if cost_id not in known:
                row = _allocation(db, run_id, cost_id)
                if row is None:
                    raise BudgetAdmissionRejected(f"Cost {cost_id!r} needs its confirmed Evaluation attribution.")
                known[cost_id] = _view(db, row)
            cost = known[cost_id]
            if cost["reporting_execution_id"] == execution["execution_id"]:
                scope = _linked_scope(db, execution, run_id)
                frozen = cost["input"]
                if scope != (set(frozen["participants"]), set(frozen["measurement_ids"])):
                    raise BudgetAdmissionRejected(f"Cost {cost_id!r} needs updated scope reconciliation.")
    return list(known.values())


def _scope_key(scope):
    return scope["meter"], scope["enforcement"], scope["participant"]


def _require_reserved_execution(db, execution, owners, timestamp):
    """Refuse a new execution under a cumulative limit without its original hold."""
    description = execution["backend_description"]
    meters = set(description["meters"]) - _BUILT_INS
    row = db.execute("SELECT * FROM evaluation_budget_reservations WHERE backend_id=? AND submission_id=?",
                     (description["backend_id"], execution["submission_id"])).fetchone()
    if row is None and not meters:
        return
    reservation, scope = None, None
    if row is not None:
        if len(owners) != 1:
            raise BudgetAdmissionRejected("A budgeted execution requires one confirmed Evaluation owner.")
        if row["closed_at"] is not None or row["execution_id"] is not None or row["held_at"] > timestamp:
            raise BudgetAdmissionRejected("This execution requires its original open cumulative budget reservation.")
        reservation = _view_reservation(db, row)
        owner = next(iter(owners))
        scope = _linked_scope(db, execution, owner)
        _require_reserved_scope(db, reservation, execution, owner, scope)
    if not meters:
        return
    for run_id in sorted(owners):
        run = get_run(db, run_id)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        if not any(limit["meter"] in meters for limit in evaluation["budget"]["limits"]):
            continue
        if len(owners) != 1:
            raise BudgetAdmissionRejected("A budgeted execution requires one confirmed Evaluation owner.")
        if scope is None:
            scope = _linked_scope(db, execution, run_id)
        limits = _limits(evaluation, description, scope[0])
        if not limits:
            continue
        if reservation is None:
            raise BudgetAdmissionRejected("This execution requires its original open cumulative budget reservation.")
        if {_scope_key(item): _amount(item["cap"]) for item in reservation["plan"]["scopes"]} != limits:
            raise BudgetAdmissionRejected("The reservation does not cover the execution's applicable budget limits.")


def _require_reserved_scope(db, reservation, execution, owner, scope=None):
    request = reservation["input"]
    if (owner != reservation["evaluation_run_id"] or execution["submission_id"] != reservation["submission_id"]
            or encode(execution["backend_description"]) != encode(request["backend_description"])
            or encode(execution["input"]) != encode(request["input"])
            or execution["versions"] != request["prepared"]["versions"]):
        raise BudgetAdmissionRejected("Prepared execution does not match the budget reservation's identity and scope.")
    if scope is None:
        scope = _linked_scope(db, execution, owner)
    if "program_actor_id" in request:
        _require_program_scope(db, reservation, execution, owner, scope)
    elif scope != (set(request["participants"]), set(request["measurement_ids"])):
        raise BudgetAdmissionRejected("Prepared execution does not match the budget reservation's identity and scope.")


def _require_program_scope(db, reservation, execution, owner, scope):
    """A Candidate's one lifetime execution can acquire verified measurement uses."""
    request = reservation["input"]
    actor_id = request["program_actor_id"]
    actor = get_actor(db, actor_id)
    resolution = json.loads(actor["resolution_json"])
    links = execution["links"]
    fixed = [{"kind": "evaluation_run", "id": owner}, {"kind": "program_run", "id": actor_id}]
    measurements = {link["id"] for link in links if link["kind"] == "measurement"}
    if (actor["evaluation_run_id"] != owner or actor["role"] != "candidate" or actor["managed"]
            or scope != ({actor["participant"]}, measurements) or set(request["participants"]) != scope[0]
            or any(link not in fixed and link["kind"] != "measurement" for link in links)
            or any(link not in links for link in fixed)
            or execution["cause_journal_id"] != resolution["service_journal_id"]
            or execution["backend_binding"] != resolution["backend_binding"]):
        raise BudgetAdmissionRejected("Candidate program budget requires its fixed actor and participant scope.")
    for identity in measurements:
        match = db.execute("""SELECT 1 FROM evaluation_measurements m JOIN evaluation_control_assignments c USING(measurement_id)
            WHERE m.measurement_id=? AND m.evaluation_run_id=? AND m.candidate_run_id=? AND m.participant=? AND c.actor_run_id=?""",
            (identity, owner, actor["candidate_run_id"], actor["participant"], actor_id)).fetchone()
        if match is None:
            raise BudgetAdmissionRejected("Candidate program budget measurement use must belong to the admitted binding.")
    if reservation["execution_id"] is None and measurements:
        raise BudgetAdmissionRejected("Candidate program budget must stage its original lifetime execution before use.")
    if reservation["closing"] is not None and measurements != set(reservation["closing"].get("measurement_ids", [])):
        raise BudgetAdmissionRejected("Settled Candidate program budget measurement scope is fixed.")
    if reservation["execution_id"] is not None:
        for allocation in db.execute("SELECT input_blob FROM evaluation_usage_allocations WHERE reporting_execution_id=? AND meter=?",
                                     (reservation["execution_id"], EXECUTION_COUNT_METER)):
            attributed = read_json(db, allocation["input_blob"])
            if set(attributed["measurement_ids"]) != measurements:
                raise BudgetAdmissionRejected("Candidate program budget measurement scope is fixed after cost attribution.")


def _check_linked_execution_budgets(db, execution_id, timestamp):
    """Check amended links in the write transaction, including inherited scope."""
    rows = db.execute("""WITH RECURSIVE affected(execution_id) AS (
            VALUES (?)
            UNION
            SELECT parent.execution_id FROM affected, evaluation_executions parent, json_each(parent.links_json) link
            WHERE json_extract(link.value, '$.kind')='execution'
              AND json_extract(link.value, '$.id')=affected.execution_id
        )
        SELECT e.execution_id, r.reservation_id FROM affected
        JOIN evaluation_executions e USING (execution_id)
        LEFT JOIN evaluation_budget_reservations r
          ON r.backend_id=e.backend_id AND r.submission_id=e.submission_id
        WHERE r.reservation_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM json_each(e.backend_description_json, '$.meters') meter
            WHERE meter.key NOT IN ('trial_count', 'wall_time_seconds')
        )""", (execution_id,)).fetchall()
    for row in rows:
        execution = _read_execution(db, row["execution_id"])
        _, owners = _links(db, execution["links"], execution_id=execution["execution_id"])
        if execution["cause_journal_id"] is not None:
            owner = _read_request(db, execution["cause_journal_id"])["evaluation_run_id"]
            if owner is not None:
                owners.add(owner)
        if row["reservation_id"] is None:
            _require_reserved_execution(db, execution, owners, timestamp)
            continue
        if len(owners) != 1:
            raise BudgetAdmissionRejected("A budgeted execution requires one confirmed Evaluation owner.")
        reservation = _view_reservation(db, _reservation(db, row["reservation_id"]))
        _require_reserved_scope(db, reservation, execution, next(iter(owners)))
        actor_id = reservation["input"].get("program_actor_id")
        if actor_id is not None:
            terminal = execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]
            if terminal or get_actor(db, actor_id)["activity_ended_at"] is not None:
                raise BudgetAdmissionRejected("Candidate program measurement links are fixed after program activity ends.")


def _charge(cost, scope):
    if cost["meter"] != scope["meter"]:
        return Fraction(0)
    if cost["unit"] != scope["unit"]:
        raise BudgetAdmissionRejected("Confirmed usage and its budget meter disagree on the unit.")
    participant = scope["participant"]
    if participant is None:
        return _amount(cost["input"]["amount"])
    if participant not in cost["input"]["participants"]:
        return Fraction(0)
    if cost["shares"] is None:
        raise BudgetAdmissionRejected(f"Cost {cost['cost_id']!r} needs its confirmed participant split.")
    return _amount(cost["shares"].get(participant, 0))


def _require_capacity(db, run_id, scopes):
    usage = _known_usage(db, run_id, {scope["meter"] for scope in scopes})
    holds = defaultdict(list)
    rows = db.execute("""SELECT execution_id,plan_blob FROM evaluation_budget_reservations
                         WHERE evaluation_run_id=? AND closed_at IS NULL""", (run_id,))
    for row in rows:
        for scope in read_json(db, row["plan_blob"])["scopes"]:
            holds[_scope_key(scope)].append((row["execution_id"], scope))

    for scope in scopes:
        by_execution = defaultdict(Fraction)
        for cost in usage:
            by_execution[cost["reporting_execution_id"]] += _charge(cost, scope)
        used = sum(by_execution.values(), Fraction(0))
        for execution_id, previous in holds[_scope_key(scope)]:
            if previous["unit"] != scope["unit"]:
                raise BudgetAdmissionRejected("Open reservations and the budget meter disagree on the unit.")
            # Confirmed actual cost already counted in used consumes the grant.
            # Credit only the reservation's canonical reporting execution.
            used += max(Fraction(0), _amount(previous["held"]) - by_execution[execution_id])
        if used + _amount(scope["held"]) > _amount(scope["cap"]):
            raise BudgetAdmissionRejected(f"Insufficient {scope['enforcement']} budget for {scope['meter']!r}.")


def _conflict(db, row, reason, attempted):
    issue_id = record_issue(db, "budget_reservation_conflict", {"reservation_id": row["reservation_id"],
                            "reason": reason, "attempted": attempted}, evaluation_run_id=row["evaluation_run_id"])
    return IdentityConflict(reason, issue_id=issue_id)


def _reservation_input(run_id, submission_id, backend_description, input, prepared, participants, measurement_ids,
                       hard_grants, allocation_computations):
    text(submission_id, "submission_id")
    text(run_id, "run_id")
    request = json_copy({"run_id": run_id, "submission_id": submission_id, "backend_description": backend_description, "input": input,
                         "prepared": prepared, "participants": _ids(participants, "participants", participant=True),
                         "measurement_ids": _ids(measurement_ids, "measurement_ids"),
                         "hard_grants": {} if hard_grants is None else hard_grants,
                         "allocation_computations": {} if allocation_computations is None else allocation_computations})
    _description(request["backend_description"])
    _prepared(request["prepared"])
    if not request["prepared"]["ready"]:
        raise ValueError("Budget reservation requires a successful first preparation.")
    _value(request["input"], request["backend_description"]["input_schema"], "Backend input")
    _value(request["prepared"]["request"], request["backend_description"]["request_schema"], "Native request")
    if type(request["hard_grants"]) is not dict or type(request["allocation_computations"]) is not dict:
        raise ValueError("Budget grants and allocation computations must be maps keyed by meter.")
    for amount in request["hard_grants"].values():
        _amount(amount)
    for computation in request["allocation_computations"].values():
        text(computation, "allocation computation ID")
    return request


def _validate_program_reservation(db, run_id, request, limits):
    actor_id = request["program_actor_id"]
    actor = get_actor(db, actor_id)
    resolution = json.loads(actor["resolution_json"])
    if (actor["evaluation_run_id"] != run_id or actor["role"] != "candidate" or actor["managed"]
            or request["participants"] != [actor["participant"]] or request["measurement_ids"]
            or request["submission_id"] != "candidate-program:" + actor_id
            or request["backend_description"] != resolution.get("backend_description")
            or set(request["backend_description"]["meters"]) - _BUILT_INS != {EXECUTION_COUNT_METER}
            or request["backend_description"]["meters"][EXECUTION_COUNT_METER]["unit"] != "executions"
            or not limits or {key[0] for key in limits} != {EXECUTION_COUNT_METER}
            or request["prepared"]["estimates"].get(EXECUTION_COUNT_METER) != 1):
        raise BudgetAdmissionRejected("Lifetime budget requires the admitted Candidate's one execution-count estimate.")
    native = {"program": resolution["program"], "sdk": resolution["sdk"], "resources": resolution["resources"],
              "start": {"message_id": "program-started:" + actor_id, "sequence": 1,
                        "payload": {"type": "program_started", "program_run_id": actor_id, "role": "candidate",
                                    "options": resolution["options"]}}}
    if encode(native) != encode(request["input"]):
        raise BudgetAdmissionRejected("Candidate budget must hold capacity for the original program startup input.")


def _reserve_candidate_program_budget(db, run_id, actor_id, native, prepared, timestamp, *, existing_only=False):
    """Admit the fixed Candidate program count within its actor admission transaction."""
    actor = get_actor(db, actor_id)
    resolution = json.loads(actor["resolution_json"])
    description = resolution["backend_description"]
    _, evaluation = _evaluation(db, run_id)
    limits = _limits(evaluation, description, [actor["participant"]])
    grants = {meter: 1 for meter, mode, _ in limits if mode == "hard"}
    submission = "candidate-program:" + actor_id
    request = _reservation_input(run_id, submission, description, native, prepared, [actor["participant"]], [], grants, None)
    request["program_actor_id"] = actor_id
    identity = "candidate-budget:" + request_digest([description["backend_id"], submission])
    if existing_only and db.execute("SELECT 1 FROM evaluation_budget_reservations WHERE reservation_id=?", (identity,)).fetchone() is None:
        raise BudgetAdmissionRejected("Original Candidate program budget was not admitted with its actor.")
    result, conflict = _reserve_locked(db, run_id, identity, request, timestamp)
    if conflict is not None:
        raise conflict
    return result


def _reserve_locked(db, run_id, reservation_id, request, timestamp):
    text(reservation_id, "reservation_id")
    backend_id, submission_id = request["backend_description"]["backend_id"], request["submission_id"]
    saved = db.execute("SELECT * FROM evaluation_budget_reservations WHERE reservation_id=? OR (backend_id=? AND submission_id=?)",
                       (reservation_id, backend_id, submission_id)).fetchall()
    if saved:
        row = saved[0]
        if len(saved) == 1 and row["reservation_id"] == reservation_id and encode(read_json(db, row["input_blob"])) == encode(request):
            return _view_reservation(db, row), None
        return None, _conflict(db, row, "Budget reservation or submission identity is already bound.", request)
    else:
        run, evaluation = _evaluation(db, run_id)
        if timestamp < run["admitted_at"] or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
            raise BudgetAdmissionRejected("Evaluation activity is outside its admission window.")
        if any(name not in evaluation["participants"] for name in request["participants"]):
            raise ValueError("Budget reservation includes an undeclared participant.")
        for identity in request["measurement_ids"]:
            row = db.execute("SELECT evaluation_run_id,participant FROM evaluation_measurements WHERE measurement_id=?",
                             (identity,)).fetchone()
            if row is None or row["evaluation_run_id"] != run_id or row["participant"] not in request["participants"]:
                raise ValueError("Budget reservation includes a measurement outside its participant scope.")
        if db.execute("SELECT 1 FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                      (backend_id, submission_id)).fetchone():
            raise BudgetAdmissionRejected("Budget must be reserved before the execution is prepared for submission.")
        limits = _limits(evaluation, request["backend_description"], request["participants"])
        if "program_actor_id" in request:
            _validate_program_reservation(db, run_id, request, limits)
        plan = _scope_amounts(db, run, evaluation, reservation_id, limits, request, timestamp)
        _require_capacity(db, run_id, plan["scopes"])
        db.execute("""INSERT INTO evaluation_budget_reservations
                      (reservation_id,evaluation_run_id,backend_id,submission_id,input_blob,plan_blob,held_at)
                      VALUES (?,?,?,?,?,?,?)""", (reservation_id, run_id, backend_id, submission_id,
                          put_json(db, request), put_json(db, plan), timestamp))
        return _view_reservation(db, _reservation(db, reservation_id)), None


def reserve_execution_budget(store, run_id, *, reservation_id, submission_id, backend_description, input, prepared,
                             participants=(), measurement_ids=(), hard_grants=None, allocation_computations=None, at=None):
    """Hold every applicable cumulative scope before the second prepare call."""
    timestamp = finite_time(at)
    request = _reservation_input(run_id, submission_id, backend_description, input, prepared, participants,
                                 measurement_ids, hard_grants, allocation_computations)
    with database(store) as db, transaction(db):
        result, conflict = _reserve_locked(db, run_id, reservation_id, request, timestamp)
    if conflict is not None:
        raise conflict
    return result


def stage_budget_submission(store, reservation_id, *, execution_id, applied_limits, at=None):
    """Bind the successfully prepared execution before any backend dispatch."""
    text(execution_id, "execution_id")
    applied_limits = json_copy(applied_limits)
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _reservation(db, reservation_id)
        saved = _view_reservation(db, row)
        if encode(applied_limits) != encode(saved["plan"]["applied_limits"]):
            raise ValueError("Submission requires the reservation's exact AppliedLimit list.")
        if row["execution_id"] == execution_id:
            return saved
        if row["execution_id"] is not None or row["closed_at"] is not None:
            raise ValueError("Budget reservation cannot stage a different execution.")
        execution = _read_execution(db, execution_id)
        normalized, owner = _owner(db, execution["links"], execution["cause_journal_id"], execution_id)
        _require_reserved_scope(db, saved, {**execution, "links": normalized}, owner)
        if (execution["created_at"] < row["held_at"] or execution["created_at"] > timestamp
                or execution["updated_at"] != execution["created_at"]
                or execution["result"] != {"status": "pending", "usage": [], "issues": []}
                or execution["state"] != {"status": "submitted", "uncertainty": True, "native": None}):
            raise ValueError("Budget submission must be staged before backend dispatch.")
        db.execute("UPDATE evaluation_budget_reservations SET execution_id=?,staged_at=? WHERE reservation_id=?",
                   (execution_id, timestamp, reservation_id))
        return _view_reservation(db, _reservation(db, reservation_id))


def _close_budget(db, row, evidence, timestamp):
    if timestamp < (row["staged_at"] if row["staged_at"] is not None else row["held_at"]):
        raise ValueError("Budget closing time precedes its reservation or staging.")
    db.execute("UPDATE evaluation_budget_reservations SET closing_blob=?,closed_at=? WHERE reservation_id=?",
               (put_json(db, evidence), timestamp, row["reservation_id"]))
    return _view_reservation(db, _reservation(db, row["reservation_id"]))


_NO_DISPATCH_PROGRAM_STATE = {"status": "rejected", "uncertainty": False, "execution_ids": [], "candidates": None}


def _candidate_no_dispatch_proof(db, actor):
    """Verify the one exceptional terminal actor state without an execution."""
    if (actor["role"] != "candidate" or actor["managed"] or actor["activity_ended_at"] is None
            or actor["state_json"] != encode(_NO_DISPATCH_PROGRAM_STATE)):
        return None
    resolution = json.loads(actor["resolution_json"])
    description = resolution.get("backend_description", {})
    submission = "candidate-program:" + actor["run_id"]
    row = db.execute("SELECT * FROM evaluation_budget_reservations WHERE backend_id=? AND submission_id=?",
                     (description.get("backend_id"), submission)).fetchone()
    if (row is None or row["evaluation_run_id"] != actor["evaluation_run_id"] or row["execution_id"] is not None
            or row["closed_at"] != actor["activity_ended_at"] or row["closing_blob"] is None
            or db.execute("SELECT 1 FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                          (row["backend_id"], submission)).fetchone()):
        return None
    saved = _view_reservation(db, row)
    if (saved["input"].get("program_actor_id") != actor["run_id"] or saved["closing"].get("kind") != "preparation_rejected"
            or saved["closing"].get("prepared", {}).get("ready") is not False):
        return None
    return saved


def candidate_no_dispatch_proof(store, actor_id):
    with database(store) as db:
        db.execute("BEGIN")
        return _candidate_no_dispatch_proof(db, get_actor(db, actor_id))


def reject_budget_preparation(store, reservation_id, *, prepared, at=None):
    """Release unsubmitted capacity after a confirmed second-prepare rejection."""
    prepared, timestamp = json_copy(prepared), finite_time(at)
    _prepared(prepared)
    if prepared["ready"]:
        raise ValueError("Releasing an unsubmitted hold requires a confirmed preparation rejection.")
    evidence = {"kind": "preparation_rejected", "prepared": prepared}
    with database(store) as db, transaction(db):
        row = _reservation(db, reservation_id)
        if row["closing_blob"] is not None:
            if encode(read_json(db, row["closing_blob"])) == encode(evidence):
                saved = _view_reservation(db, row)
                actor_id = saved["input"].get("program_actor_id")
                if actor_id is not None and _candidate_no_dispatch_proof(db, get_actor(db, actor_id)) is None:
                    raise ValueError("Saved Candidate budget rejection lacks its original actor termination proof.")
                return saved
            raise ValueError("Budget reservation already has different closing evidence.")
        if row["execution_id"] is not None or db.execute(
                "SELECT 1 FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                (row["backend_id"], row["submission_id"])).fetchone():
            raise ValueError("A possibly dispatched execution requires its confirmed final metering.")
        saved = _close_budget(db, row, evidence, timestamp)
        actor_id = saved["input"].get("program_actor_id")
        if actor_id is not None:
            actor = get_actor(db, actor_id)
            if (actor["state_json"] is not None or actor["activity_ended_at"] is not None or timestamp < actor["admitted_at"]
                    or actor["evaluation_run_id"] != row["evaluation_run_id"]):
                raise ValueError("Candidate preparation rejection requires its undispatched original actor.")
            db.execute("UPDATE evaluation_actors SET state_json=?,activity_ended_at=? WHERE run_id=?",
                       (encode(_NO_DISPATCH_PROGRAM_STATE), timestamp, actor_id))
            if _candidate_no_dispatch_proof(db, get_actor(db, actor_id)) is None:
                raise ValueError("Candidate preparation rejection did not establish a terminal absence proof.")
            from ._evaluation_results import _refresh_report_if_supported

            _refresh_report_if_supported(db, actor["evaluation_run_id"], at=timestamp)
        return saved


def settle_execution_budget(store, reservation_id, *, final_cost_ids, metering_evidence, at=None):
    """Release unused holds only after terminal execution and complete metering."""
    final_cost_ids = sorted(_ids(final_cost_ids, "final_cost_ids"))
    metering_evidence = json_copy(metering_evidence)
    if type(metering_evidence) is not dict or metering_evidence.get("complete") is not True:
        raise ValueError("Settlement requires the coordinator's confirmed complete metering evidence.")
    timestamp = finite_time(at)
    closing = {"kind": "settled", "final_cost_ids": final_cost_ids, "metering_evidence": metering_evidence}
    with database(store) as db, transaction(db):
        row = _reservation(db, reservation_id)
        saved = _view_reservation(db, row)
        if "program_actor_id" in saved["input"]:
            if row["execution_id"] is None:
                raise ValueError("Budget settlement requires a staged Candidate execution.")
            actor = get_actor(db, saved["input"]["program_actor_id"])
            if actor["activity_ended_at"] is None:
                raise ValueError("Candidate budget settlement requires its program's confirmed activity end.")
            execution = _read_execution(db, row["execution_id"])
            scope = _linked_scope(db, execution, row["evaluation_run_id"])
            _require_reserved_scope(db, saved, execution, row["evaluation_run_id"], scope)
            closing["measurement_ids"] = sorted(scope[1])
        if saved["closing"] is not None:
            original = {key: saved["closing"].get(key) for key in closing}
            if encode(original) == encode(closing):
                return saved
            raise ValueError("Budget reservation already has different closing evidence.")
        if row["execution_id"] is None:
            raise ValueError("Budget settlement requires a staged execution.")
        if metering_evidence.get("execution_id") != row["execution_id"]:
            raise ValueError("Complete metering evidence must name the staged execution.")
        execution = _read_execution(db, row["execution_id"])
        if execution["state"]["uncertainty"] or execution["state"]["status"] not in _TERMINAL:
            raise ValueError("Budget settlement requires a confirmed terminal execution.")
        if timestamp < execution["updated_at"]:
            raise ValueError("Budget settlement precedes the execution's latest observation.")
        scopes = saved["plan"]["scopes"]
        meters = {scope["meter"] for scope in scopes}
        expected = {usage["cost_id"] for usage in execution["result"]["usage"] if usage["meter"] in meters}
        if expected != set(final_cost_ids):
            raise ValueError("Final metering must reconcile all reported costs for reserved meters.")
        costs = []
        for identity in final_cost_ids:
            cost = _allocation(db, row["evaluation_run_id"], identity)
            if cost is None or cost["attributed_at"] > timestamp or (cost["allocated_at"] is not None and cost["allocated_at"] > timestamp):
                raise ValueError("Final metering requires prior confirmed cost attribution and splits.")
            costs.append(_view(db, cost))
        overruns = []
        canonical = [cost for cost in costs if cost["reporting_execution_id"] == execution["execution_id"]]
        for scope in scopes:
            # Validate all reported costs and required splits, then measure the
            # execution's own cost for overrun detection.
            for cost in costs:
                _charge(cost, scope)
            actual = sum((_charge(cost, scope) for cost in canonical), Fraction(0))
            if scope["enforcement"] == "hard" and scope["participant"] is not None and actual > _amount(scope["held"]):
                overruns.append({"meter": scope["meter"], "participant": scope["participant"]})
        for limit in saved["plan"]["applied_limits"]:
            if limit["enforcement"] != "hard":
                continue
            actual = sum((_amount(cost["input"]["amount"]) for cost in canonical if cost["meter"] == limit["meter"]), Fraction(0))
            if actual > _amount(limit["limit"]):
                overruns.append({"meter": limit["meter"], "participant": None})
        closing["hard_overruns"] = overruns
        if overruns:
            closing["issue_id"] = record_issue(db, "budget_hard_overrun", {
                "reservation_id": reservation_id, "cost_ids": final_cost_ids, "scopes": overruns, "settled_at": timestamp,
            }, evaluation_run_id=row["evaluation_run_id"])
        return _close_budget(db, row, closing, timestamp)
