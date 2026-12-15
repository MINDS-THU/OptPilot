"""Freeze Schedule triggers, inputs and outcomes in the Evaluation ledger."""

from __future__ import annotations

from fractions import Fraction
from itertools import islice
import json
import math
from uuid import uuid4

from ._active_schemas import SCHEDULE_CAUSE_SQL, SCHEDULE_LOOKUP_SQL, SCHEDULE_SCOPE_SQL
from ._content_identity import request_digest
from ._evaluation_advances import _validated_system_advance
from ._evaluation_computations import _CLOCK_THRESHOLD_RESOLUTION, _get_computation, _owned_function
from ._evaluation_measurements import _get_measurement, _request_measurement_close, _task
from ._evaluation_records import _guard, _record_view, _shape, _value_issues
from ._evaluation_requests import _read_request
from ._evaluation_sources import _attach_record_ids, _call_identity, _request_assigned, _senders, resolve_function_sources
from ._evaluation_store import IdentityConflict, finite_time, fixed_definition, get_run, json_copy, put_json, read_json, record_issue
from ._experiment_store import database, encode, transaction

_PURPOSE = {"reward": "task_reward", "stop": "task_stop", "condition": "scheduled_condition"}
_CALL_TYPES = ("call", "call_status", "call_progress", "call_result")


def _declaration(db, measurement, slot, target):
    if slot not in _PURPOSE:
        raise ValueError("Schedule must name Task.reward, Task.stop or a ConditionCheck.")
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    if slot == "condition":
        checks = instance["background"]["checks"]
        if type(target) is not int or not 0 <= target < len(checks) or "schedule" not in checks[target]:
            raise ValueError("Schedule must name a fixed scheduled ConditionCheck index.")
        return checks[target]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    declaration = task.get(slot)
    if declaration is None:
        raise ValueError("The fixed Task does not declare this schedule.")
    if slot == "reward" and target not in declaration["recipients"]:
        raise ValueError("Reward must name one declared recipient decision.")
    if slot == "stop" and target is not None:
        raise ValueError("Stop applies to a whole measurement.")
    return declaration


def _target_key(slot):
    return "condition_index" if slot == "condition" else "decision"


def _target(slot, decision, condition_index):
    if slot == "condition":
        if decision is not None:
            raise ValueError("A ConditionCheck schedule takes a condition_index.")
        return condition_index
    if condition_index is not None:
        raise ValueError("Only ConditionCheck schedules take a condition_index.")
    return decision


def _scope(measurement_id, slot, target):
    return "task-schedule:" + request_digest([measurement_id, slot, target]) + ":"


def _identity(proof):
    return "schedule-" + request_digest([proof["measurement_id"], proof["slot"], proof[_target_key(proof["slot"])],
                                         proof["at_end"], proof["read_at"]])


def _clock_threshold(declaration):
    compute = declaration["compute"]
    return compute if compute.get("kind") == "elapsed_system_time_at_least" else None


def _threshold_resolution(rule, proof):
    return {"format": _CLOCK_THRESHOLD_RESOLUTION, "rule": rule, **proof["system_advance"]}


def _threshold_result(value):
    seconds = value["sources"]["seconds"]["value"]
    if type(seconds) is not int or seconds <= 0:
        return None
    context = value["context"]
    start = Fraction(str(context["measurement_start"]["system_time"]))
    observed = Fraction(str(context["read_at"]["system_time"]))
    return observed >= start + seconds


def _boundary(record):
    return {key: record[key] for key in ("position", "wall_time", "system_time")}


def _not_before(a, b):
    return a["position"] >= b["position"] and a["wall_time"] >= b["wall_time"]


def _matching_record(db, measurement, row, schedule, streams):
    if row is None or row["system_id"] != measurement["system_id"] or row["sender_id"] not in streams:
        return None
    record = _record_view(db, row)
    body, boundary = record["payload"], _boundary(record)
    for trigger in schedule.get("on", []):
        kind, name = trigger["kind"], trigger["name"]
        if kind == "event" and body["type"] == "event" and body["event"] == name:
            return boundary
        if kind == "call" and body["type"] in _CALL_TYPES:
            operation, owner = _call_identity(db, measurement, row["call_id"], boundary, streams)
            if operation == name and (trigger.get("origin", "measurement") == "system" or owner == measurement["measurement_id"]):
                return boundary
        if (kind == "request" and body["type"] == "operation_requested" and body["operation"] == name
                and _request_assigned(db, measurement, row["record_id"])):
            return boundary
    return None


def _edge_boundary(measurement, trigger, schedule):
    _shape(trigger, ("kind",), label="Schedule boundary trigger")
    kind = trigger["kind"]
    if kind not in ("start", "end"):
        raise ValueError("Supported Schedule triggers are start, record, periodic and end.")
    raw = measurement[kind + "_json"]
    return json.loads(raw) if raw is not None and schedule.get("at_" + kind, False) else None


def _saved(db, row):
    raw = row["cause_key"].split(":", 2)
    if len(raw) != 3 or raw[0] != "task-schedule":
        raise ValueError("Computation lacks a Schedule proof.")
    proof = json.loads(raw[2])
    _shape(proof, ("identity", "measurement_id", "slot", "trigger", "at_end", "read_at",
                   "input_digest", "evidence", "missing_error", "sender_ids", _target_key(proof.get("slot"))),
           ("system_advance",), label="Schedule proof")
    measurement = _get_measurement(db, proof["measurement_id"])
    slot, target = proof["slot"], proof[_target_key(proof["slot"])]
    declaration = _declaration(db, measurement, slot, target)
    rule = _clock_threshold(declaration) if slot == "stop" else None
    if rule is not None:
        _shape(proof.get("system_advance"), ("advance_journal_id", "poll_journal_id"),
               label="System-clock threshold evidence")
        if (json.loads(row["resolution_json"]) != _threshold_resolution(rule, proof)
                or json.loads(row["attempts_json"]) or row["finished_at"] is None):
            raise ValueError("System-clock threshold requires a settled result from its original checkpoint.")
    elif "system_advance" in proof:
        raise ValueError("Schedule proof has unexpected system-clock threshold evidence.")
    if slot == "condition":
        owner, pointer = measurement["task_instance_version"], f"/spec/background/checks/{target}/compute"
    else:
        instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
        owner, pointer = instance["task"], f"/spec/{slot}/compute"
    value = read_json(db, row["input_blob"])
    if (row["cause_key"] != _scope(proof["measurement_id"], slot, target) + encode(proof)
            or proof["identity"] != _identity(proof) or row["purpose"] != _PURPOSE[slot]
            or row["evaluation_run_id"] != measurement["evaluation_run_id"] or row["owner_version"] != owner
            or row["function_pointer"] != pointer or request_digest(value) != proof["input_digest"]
            or value["context"]["read_at"] != proof["read_at"]):
        raise ValueError("Scheduled computation differs from its fixed Schedule proof.")
    result = {"computation_id": row["computation_id"], "proof": proof, "input": value,
              "source": {"owner_version": row["owner_version"], "function_pointer": row["function_pointer"],
                         "input": value, "evidence": proof["evidence"], "missing_error": proof["missing_error"]},
              "outcome": "pending", "finished_at": row["finished_at"]}
    if row["finished_at"] is None:
        return result
    if row["output_blob"] is None:
        return {**result, "outcome": "failed", "error": json.loads(row["error_json"])}
    output = read_json(db, row["output_blob"])
    if rule is not None and (proof["missing_error"] or output is not _threshold_result(value) or type(output) is not bool):
        raise ValueError("System-clock threshold result differs from its fixed input.")
    if proof["slot"] == "stop":
        if type(output) is bool:
            return {**result, "outcome": "stop" if output else "continue"}
        failure = {"kind": "invalid_stop_result", "message": "Task.stop requires a boolean result."}
    elif slot == "condition":
        if output is True:
            return {**result, "outcome": "pass"}
        if output is False:
            return {**result, "outcome": "condition_not_met"}
        failure = {"kind": "invalid_condition_result", "message": "ConditionCheck requires a boolean result."}
    else:
        issues = _value_issues(output, declaration["schema"], "reward")
        if not issues:
            return {**result, "outcome": "reward", "data": output}
        failure = {"kind": "invalid_reward_result", "issues": issues}
    return {**result, "outcome": "failed", "error": failure}


_SCOPED_COMPUTATIONS = f"""SELECT * FROM evaluation_computations WHERE evaluation_run_id=? AND purpose=?
    AND {SCHEDULE_CAUSE_SQL} AND {SCHEDULE_SCOPE_SQL}=?"""


def _scope_params(measurement, slot, target):
    return measurement["evaluation_run_id"], _PURPOSE[slot], _scope(measurement["measurement_id"], slot, target)


def _entries(db, measurement, slot, target, *, limit):
    return db.execute(_SCOPED_COMPUTATIONS + " ORDER BY rowid DESC LIMIT ?",
                      (*_scope_params(measurement, slot, target), limit))


def _find(db, measurement, slot, target, field, value):
    # The nested trigger object is written with the same canonical JSON encoder.
    key = encode(value) if field == "trigger" else value
    return db.execute(_SCOPED_COMPUTATIONS + f" AND {SCHEDULE_LOOKUP_SQL[field]}=? ORDER BY rowid DESC LIMIT 1",
                      (*_scope_params(measurement, slot, target), key)).fetchone()


def _state(db, measurement, slot, target):
    rows = _entries(db, measurement, slot, target, limit=2)
    row = rows.fetchone()
    last = _saved(db, row) if row is not None else None
    final = last if last is not None and last["proof"]["at_end"] else None
    earlier = rows.fetchone() if final is not None else None
    return {"last": last,
            "last_regular": last if final is None else _saved(db, earlier) if earlier is not None else None,
            "final": final,
            "pending": last if last is not None and last["outcome"] == "pending" else None}


def read_schedule_state(store, measurement_id, *, slot, decision=None, condition_index=None):
    with database(store) as db:
        db.execute("BEGIN")
        measurement = _get_measurement(db, measurement_id)
        target = _target(slot, decision, condition_index)
        _declaration(db, measurement, slot, target)
        return _state(db, measurement, slot, target)


def _read_scheduled_computation(db, computation_id):
    item = _saved(db, _get_computation(db, computation_id))
    proof = item["proof"]
    if "system_advance" in proof:
        original = proof["system_advance"]
        journal = _read_request(db, original["advance_journal_id"])
        receipt = _validated_system_advance(db, journal)
        measurement = _get_measurement(db, proof["measurement_id"])
        if (receipt["connection_id"] != measurement["connection_id"] or receipt["boundary"] != proof["read_at"]
                or receipt["poll_journal_id"] != original["poll_journal_id"]):
            raise ValueError("System-clock threshold evidence differs from its original Advance and poll.")
    return item


def read_scheduled_computation(store, computation_id):
    with database(store) as db:
        db.execute("BEGIN")
        return _read_scheduled_computation(db, computation_id)


def _can_prepare(measurement, slot, at_end):
    if measurement["start_json"] is None or (slot != "condition" and measurement["context_computation_id"] is None):
        return False
    if at_end:
        return measurement["status"] == "closing" and measurement["end_json"] is not None
    return measurement["status"] == "running"


def _eligible_records(db, measurement, cut, schedule, streams):
    if not streams or not schedule.get("on"):
        return
    rows = db.execute("""SELECT * FROM evaluation_message_records
        WHERE system_id=? AND position>? AND wall_time>=? ORDER BY position""",
        (measurement["system_id"], cut["position"], cut["wall_time"]))
    for row in rows:
        boundary = _matching_record(db, measurement, row, schedule, streams)
        if boundary is not None:
            yield {"kind": "record", "record_id": row["record_id"]}, boundary


def _wall_deadline(origin, interval, earliest):
    """Find the first positive tick that rounds to at least earliest."""
    previous_float = math.nextafter(earliest, -math.inf)
    if not math.isfinite(earliest):
        return None
    tick = 1
    if math.isfinite(previous_float):
        midpoint = (Fraction(previous_float) + Fraction(earliest)) / 2
        tick = max(tick, math.ceil((midpoint - origin) / interval))
    try:
        due = float(origin + tick * interval)
        if due < earliest:  # The exact midpoint rounded down to the even float.
            tick += 1
            due = float(origin + tick * interval)
    except OverflowError:
        return None
    return tick, due


def _cut_order(cut):
    return cut["position"], cut["wall_time"]


def _next_wall_tick(db, measurement, origin, interval, start, previous, at):
    earliest = previous["wall_time"]
    while True:
        deadline = _wall_deadline(origin, interval, earliest)
        if deadline is None or deadline[1] > at:
            return None
        tick, due = deadline
        row = db.execute("""SELECT * FROM evaluation_message_records WHERE system_id=?
            AND position>? AND wall_time<=? ORDER BY position DESC LIMIT 1""",
            (measurement["system_id"], start["position"], due)).fetchone()
        cut = {"position": start["position"] if row is None else row["position"],
               "wall_time": due, "system_time": None}
        # At a record's exact cut, use that record's own clock observation.
        if row is not None and row["wall_time"] == due:
            cut = _boundary(_record_view(db, row))
        if _cut_order(cut) > _cut_order(previous):
            return {"kind": "periodic", "tick": tick}, cut
        earliest = math.nextafter(due, math.inf)


def _system_stop(task):
    schedule = task.get("stop", {}).get("schedule", {})
    return schedule if schedule.get("every", {}).get("clock") == "system" else None


def _system_tick(start, schedule, tick):
    if start["system_time"] is None:
        raise ValueError("System-clock Stop requires an authenticated measurement start clock.")
    origin = Fraction(str(start["system_time"]))
    interval = Fraction(str(schedule["every"]["seconds"]))
    try:
        due = float(origin + tick * interval)
        previous = float(origin + (tick - 1) * interval)
    except OverflowError as error:
        raise ValueError("System-clock Stop deadline is outside the supported clock range.") from error
    if not math.isfinite(due) or due <= previous:
        raise ValueError("System-clock Stop interval cannot be represented at the current clock.")
    return due


def _exact_advances(db, connection_id, after, at):
    rows = db.execute("""SELECT journal_id FROM evaluation_requests
        WHERE channel='adapter' AND method='advance' AND connection_id=?
        AND json_type(progress_json,'$.system_advance')='object'
        AND json_extract(progress_json,'$.system_advance.boundary.system_time')>?
        AND json_extract(progress_json,'$.system_advance.boundary.position')>=?
        AND json_extract(progress_json,'$.system_advance.boundary.wall_time')>=?
        AND json_extract(progress_json,'$.system_advance.confirmed_at')<=? ORDER BY rowid""",
                      (connection_id, after["system_time"], after["position"], after["wall_time"], at))
    for row in rows:
        journal = _read_request(db, row["journal_id"])
        if "to_system_time" in journal["params"]["until"]:
            receipt = _validated_system_advance(db, journal)
            boundary = receipt["boundary"]
            # Wall time can have equal adjacent readings even when the exact
            # external clock advanced. Stop ticks are ordered by that clock;
            # require the other two boundary coordinates to stay monotone.
            if (boundary["system_time"] > after["system_time"]
                    and boundary["position"] >= after["position"]
                    and boundary["wall_time"] >= after["wall_time"]):
                yield receipt


def _system_triggers(db, measurement, previous, schedule, at):
    start = json.loads(measurement["start_json"])
    last = _state(db, measurement, "stop", None)["last_regular"]
    last_trigger = {} if last is None else last["proof"]["trigger"]
    tick = last_trigger.get("tick", 0) + 1
    due = _system_tick(start, schedule, tick)
    for receipt in _exact_advances(db, measurement["connection_id"], previous, at):
        cut = receipt["boundary"]
        if cut["system_time"] > due:
            raise ValueError("An exact system advance passed an unprocessed Stop deadline.")
        if cut["system_time"] == due and _not_before(cut, previous):
            yield {"kind": "periodic", "tick": tick}, receipt
            return


def _system_advance_plan(db, connection, params, at):
    """Bind a Procedure advance to the next Stop deadline before Adapter dispatch."""
    active = []
    for measurement in db.execute("""SELECT m.* FROM evaluation_measurements m
        JOIN evaluation_connections c USING(connection_id) WHERE c.system_id=?
        AND m.status IN ('preparing','running','closing') ORDER BY m.rowid""", (connection["system_id"],)):
        _, task = _task(db, measurement)
        schedule = _system_stop(task)
        if schedule is not None:
            active.append((measurement, schedule))
    if not active:
        return None
    if any(item["connection_id"] != connection["connection_id"] for item, _ in active):
        return "unsupported", "Only the owning connection may advance during a system-clock Stop."
    if any(item["status"] != "running" or item["context_computation_id"] is None for item, _ in active):
        return "pending", "The system-clock Stop measurement is starting or closing."
    if not ({"seconds"} == set(params["until"])
            or {"from_system_time", "to_system_time"} == set(params["until"])):
        return "unsupported", "System-clock Stop requires advance_system with seconds or an exact system time."

    limits = []
    starts = []
    for measurement, schedule in active:
        state = _state(db, measurement, "stop", None)
        start = json.loads(measurement["start_json"])
        starts.append(start)
        last = state["last_regular"]
        trigger = {} if last is None else last["proof"]["trigger"]
        if state["pending"] is not None or (last is None and schedule.get("at_start", False)):
            return "pending", "The system-clock Stop computation must settle before the next advance."
        previous = start if last is None else last["proof"]["read_at"]
        if next(_system_triggers(db, measurement, previous, schedule, at), None) is not None:
            return "pending", "The system-clock Stop deadline must be evaluated before the next advance."
        limits.append(_system_tick(start, schedule, trigger.get("tick", 0) + 1))

    latest = max(starts, key=_cut_order)
    # The last settled Stop already validates all earlier checkpoints. Use
    # that retained cut to avoid rechecking the run's complete advance history.
    for measurement, _ in active:
        last = _state(db, measurement, "stop", None)["last_regular"]
        if last is not None and last["proof"]["read_at"]["system_time"] > latest["system_time"]:
            latest = last["proof"]["read_at"]
    current = latest["system_time"]
    for receipt in _exact_advances(db, connection["connection_id"], latest, at):
        current = receipt["boundary"]["system_time"]

    limit = Fraction(str(min(limits)))
    if "to_system_time" in params["until"]:
        if params["until"]["from_system_time"] != current:
            return "rejected", f"Expected current system time {current}."
        requested = Fraction(str(params["until"]["to_system_time"]))
        requested = min(requested, limit)
    else:
        requested = Fraction(str(current)) + Fraction(str(params["until"]["seconds"]))
        requested = min(requested, limit)
    target = float(requested)
    if target <= current:
        return "rejected", "Advance duration does not form a strictly later system time."
    return "ok", {**params, "until": {"from_system_time": current, "to_system_time": target}}


def _regular_triggers(db, measurement, previous, schedule, streams, at):
    records = _eligible_records(db, measurement, previous, schedule, streams)
    periodic = schedule.get("every")
    if periodic is None:
        yield from records
        return
    if periodic["clock"] == "system":
        for trigger, receipt in _system_triggers(db, measurement, previous, schedule, at):
            yield trigger, receipt["boundary"]
        return
    start = json.loads(measurement["start_json"])
    origin, interval = Fraction(str(start["wall_time"])), Fraction(str(periodic["seconds"]))
    record = next(records, None)
    while True:
        timer = _next_wall_tick(db, measurement, origin, interval, start, previous, at)
        if timer is not None and (record is None or _cut_order(timer[1]) < _cut_order(record[1])):
            trigger, previous = timer
        elif record is not None:
            # A matching record at exactly the timer cut covers both triggers.
            trigger, previous = record
            record = next(records, None)
        else:
            return
        yield trigger, previous


def read_schedule_triggers(store, measurement_id, *, slot, sender_ids, coordinator_id,
                           decision=None, condition_index=None, limit=16, at=None):
    """Return the next page of eligible trigger identities in recorded order."""
    if type(limit) is not int or not 1 <= limit <= 256:
        raise ValueError("Schedule trigger page limit must be between 1 and 256.")
    timestamp = finite_time(at)
    with database(store) as db:
        db.execute("BEGIN")
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        target = _target(slot, decision, condition_index)
        schedule = _declaration(db, measurement, slot, target)["schedule"]
        state = _state(db, measurement, slot, target)
        if state["pending"] is not None:
            return [state["pending"]["proof"]["trigger"]]
        if _can_prepare(measurement, slot, True):
            return [{"kind": "end"}] if schedule.get("at_end", False) and state["final"] is None else []
        if not _can_prepare(measurement, slot, False):
            return []
        last = state["last_regular"]
        if slot != "condition" and last is None and schedule.get("at_start", False):
            return [{"kind": "start"}]
        start = json.loads(measurement["start_json"])
        cut = start if last is None else last["proof"]["read_at"]
        streams = _senders(db, measurement, sender_ids)
        return [trigger for trigger, _ in islice(_regular_triggers(db, measurement, cut, schedule, streams, timestamp), limit)]


def _prepare(db, measurement, slot, target, trigger, sender_ids, *, at, recover=True):
    declaration = _declaration(db, measurement, slot, target)
    schedule = declaration["schedule"]
    threshold = slot == "stop" and _clock_threshold(declaration) is not None
    streams = _senders(db, measurement, sender_ids)
    kind = trigger.get("kind") if isinstance(trigger, dict) else None
    at_end = kind == "end"
    if recover:
        row = _find(db, measurement, slot, target, "trigger", trigger)
        if row is not None:
            item = _saved(db, row)
            return {"proof": item["proof"], "source": item["source"]}
    # The mandatory initial ConditionCheck already serves at_start.
    if slot == "condition" and kind == "start":
        return None
    if not _can_prepare(measurement, slot, at_end):
        return None
    last = _state(db, measurement, slot, target)["last"]
    start = json.loads(measurement["start_json"])
    previous = start if last is None else last["proof"]["read_at"]
    if last is not None and (last["outcome"] == "pending" or last["proof"]["at_end"]):
        return None
    if kind in ("record", "periodic"):
        if kind == "record":
            _shape(trigger, ("kind", "record_id"), label="Schedule record trigger")
            if not isinstance(trigger["record_id"], str) or not trigger["record_id"]:
                raise ValueError("Schedule record trigger requires an original record ID.")
        else:
            _shape(trigger, ("kind", "tick"), label="Periodic Schedule trigger")
            if type(trigger["tick"]) is not int or trigger["tick"] < 1:
                raise ValueError("Schedule tick must be a positive integer.")
        if slot != "condition" and last is None and schedule.get("at_start", False):
            return None
        if threshold:
            checkpoint = next(_system_triggers(db, measurement, previous, schedule, at), None)
            candidate = None if checkpoint is None else (checkpoint[0], checkpoint[1]["boundary"])
        else:
            candidate = next(_regular_triggers(db, measurement, previous, schedule, streams, at), None)
        if candidate is None or candidate[0] != trigger:
            return None
        cut = candidate[1]
    else:
        cut = _edge_boundary(measurement, trigger, schedule)
    if cut is None or not _not_before(cut, previous):
        return None
    base = {"measurement_id": measurement["measurement_id"], "slot": slot, _target_key(slot): target,
            "trigger": trigger, "at_end": at_end, "read_at": cut}
    identity = _identity(base)
    row = _find(db, measurement, slot, target, "identity", identity)
    if row is not None:
        item = _saved(db, row)
        return {"proof": item["proof"], "source": item["source"]} if recover else None
    context = {"measurement_id": measurement["measurement_id"], "measurement_start": start,
               "measurement_end": cut if at_end else None, "read_at": cut,
               "interval": {"start": previous, "end": cut}}
    if slot == "reward":
        context["decision"] = target
    request_record_id = None
    if kind == "record":
        original = db.execute("SELECT payload_type FROM evaluation_message_records WHERE record_id=?", (trigger["record_id"],)).fetchone()
        if original["payload_type"] == "operation_requested":
            request_record_id = trigger["record_id"]
    source = resolve_function_sources(db, measurement["measurement_id"], slot=slot, context=context,
                                      sender_ids=list(streams), decision=target if slot == "reward" else None,
                                      condition_index=target if slot == "condition" else None,
                                      request_record_id=request_record_id)
    proof = {**base, "identity": identity, "input_digest": request_digest(source["input"]),
             "evidence": source["evidence"], "missing_error": source["missing_error"], "sender_ids": list(streams)}
    if threshold:
        receipt = checkpoint[1]
        proof["system_advance"] = {"advance_journal_id": receipt["journal_id"], "poll_journal_id": receipt["poll_journal_id"]}
    return {"proof": proof, "source": source}


def read_scheduled_input(store, measurement_id, *, slot, trigger, sender_ids, coordinator_id,
                         decision=None, condition_index=None, at=None):
    trigger, timestamp = json_copy(trigger), finite_time(at)
    with database(store) as db:
        db.execute("BEGIN")
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        plan = _prepare(db, measurement, slot, _target(slot, decision, condition_index), trigger, sender_ids, at=timestamp)
        if plan is not None and at is not None and plan["proof"]["read_at"]["wall_time"] > timestamp:
            raise ValueError("Schedule read boundary lies after the supplied confirmation time.")
        return plan


def admit_scheduled_computation(store, plan, *, resolution=None, resolution_error=None, coordinator_id, at=None):
    """Admit exactly one computation for the fixed trigger and source cut."""
    plan, timestamp = json_copy(plan), finite_time(at)
    if resolution_error is not None:
        if not isinstance(resolution_error, str) or not resolution_error or resolution is not None:
            raise ValueError("A failed function resolution requires diagnostics and cannot include a resolution.")
    provided = plan["proof"]
    conflict = None
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, provided["measurement_id"])
        _guard(db, coordinator_id, measurement["system_id"])
        slot, target = provided["slot"], provided[_target_key(provided["slot"])]
        declaration = _declaration(db, measurement, slot, target)
        rule = _clock_threshold(declaration) if slot == "stop" else None
        if rule is not None and (resolution is not None or resolution_error is not None):
            raise ValueError("System-clock threshold resolution comes from its original Advance and poll.")
        existing = _find(db, measurement, slot, target, "identity", provided["identity"])
        if existing is not None:
            result = _saved(db, existing)
            if (encode(plan) != encode({"proof": result["proof"], "source": result["source"]})
                    or (resolution is not None and encode(resolution) != existing["resolution_json"])
                    or (resolution_error is not None and result.get("error", {}) !=
                        {"kind": "function_resolution_failed", "message": resolution_error})):
                issue = record_issue(db, "schedule_identity_conflict", {
                    "measurement_id": measurement["measurement_id"], "computation_id": result["computation_id"],
                    "original": result["proof"], "attempted": provided,
                }, evaluation_run_id=measurement["evaluation_run_id"], system_id=measurement["system_id"])
                conflict = IdentityConflict("Schedule identity already has different fixed content.", issue_id=issue)
        else:
            fresh = _prepare(db, measurement, slot, target, provided["trigger"], provided["sender_ids"], at=timestamp, recover=False)
            if fresh is None or encode(fresh) != encode(plan):
                name = "ConditionCheck" if slot == "condition" else "Task"
                raise ValueError(f"Schedule plan differs from its fixed {name} trigger and Sources.")
            run = get_run(db, measurement["evaluation_run_id"])
            if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                raise ValueError("Schedule admission requires an active Evaluation.")
            if timestamp < max(run["admitted_at"], provided["read_at"]["wall_time"]):
                raise ValueError("Schedule admission cannot precede its Evaluation or trigger.")
            source = plan["source"]
            output = None
            failure = None
            if rule is None:
                _owned_function(db, run, source["owner_version"], source["function_pointer"])
            if source["missing_error"]:
                if resolution is not None or resolution_error is not None:
                    raise ValueError("A schedule with a required Source missing cannot execute.")
                failure = {"kind": "source_unavailable", "missing_error": source["missing_error"], "evidence": source["evidence"]}
            elif rule is not None:
                output = _threshold_result(source["input"])
                if output is None:
                    failure = {"kind": "invalid_stop_threshold", "message": "System-clock threshold seconds must be a positive integer."}
            elif resolution_error is not None:
                failure = {"kind": "function_resolution_failed", "message": resolution_error}
            elif not isinstance(resolution, dict):
                raise ValueError("An executable schedule requires its fixed FunctionRuntime resolution.")
            computation_id = "computation-" + uuid4().hex
            key = _scope(measurement["measurement_id"], slot, target) + encode(provided)
            fixed_resolution = _threshold_resolution(rule, provided) if rule is not None else {} if failure else resolution
            db.execute("""INSERT INTO evaluation_computations
                (computation_id,evaluation_run_id,purpose,owner_version,function_pointer,cause_key,input_blob,
                 resolution_json,output_blob,error_json,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (computation_id, run["id"], _PURPOSE[slot], source["owner_version"], source["function_pointer"],
                 key, put_json(db, source["input"]), encode(fixed_resolution),
                 None if output is None else put_json(db, output),
                 None if failure is None else encode(failure), timestamp if rule is not None or failure else None))
            _attach_record_ids(db, measurement["measurement_id"], source["evidence"]["record_ids"])
            if slot == "condition":
                conditions = json.loads(measurement["condition_records_json"])
                db.execute("UPDATE evaluation_measurements SET condition_records_json=? WHERE measurement_id=?",
                           (encode([*conditions, computation_id]), measurement["measurement_id"]))
            result = _settle_scheduled_computation(db, _get_computation(db, computation_id), timestamp)
    if conflict is not None:
        raise conflict
    return result


def _schedule_measurement_ids(db, row):
    return [_saved(db, row)["proof"]["measurement_id"]]


def _settle_scheduled_computation(db, row, timestamp):
    """Apply the outcome alongside the raw FunctionRef result, in one transaction."""
    result = _saved(db, row)
    proof = result["proof"]
    measurement = _get_measurement(db, proof["measurement_id"])
    if result["outcome"] == "pending":
        return result
    if result["finished_at"] < proof["read_at"]["wall_time"]:
        raise ValueError("A scheduled result cannot precede its trigger boundary.")
    if result["outcome"] in ("failed", "condition_not_met"):
        kind = "condition_not_met" if result["outcome"] == "condition_not_met" else "scheduled_computation_failed"
        issues = json.loads(measurement["issues_json"])
        previous = db.execute("""SELECT evidence_blob FROM evaluation_evidence_issues
            WHERE evaluation_run_id=? AND kind=?""", (row["evaluation_run_id"], kind))
        if not any(read_json(db, item["evidence_blob"])["computation_id"] == row["computation_id"] for item in previous):
            issue = record_issue(db, kind, {
                "computation_id": row["computation_id"], "proof": proof, "error": result.get("error"),
            }, evaluation_run_id=row["evaluation_run_id"], system_id=measurement["system_id"])
            db.execute("UPDATE evaluation_measurements SET issues_json=? WHERE measurement_id=?",
                       (encode([*issues, issue]), measurement["measurement_id"]))
        _request_measurement_close(db, _get_measurement(db, measurement["measurement_id"]), "failed",
                                   max(timestamp, measurement["updated_at"]))
    elif result["outcome"] == "stop" and measurement["status"] == "running":
        _request_measurement_close(db, measurement, "task_stop", max(timestamp, measurement["updated_at"]))
    return result


def finish_scheduled_computation(store, computation_id, *, coordinator_id, at=None):
    """Read and settle the original immutable computation outcome."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        row = _get_computation(db, computation_id)
        proof = _saved(db, row)["proof"]
        measurement = _get_measurement(db, proof["measurement_id"])
        _guard(db, coordinator_id, measurement["system_id"])
        return _settle_scheduled_computation(db, row, timestamp)


def _require_schedule_completion(db, measurement):
    """Keep the measurement closing while an admitted or final computation is pending."""
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    checks = instance["background"]["checks"]
    if checks:
        pending_initial = db.execute("""SELECT 1 FROM evaluation_computations WHERE purpose='initial_check'
            AND finished_at IS NULL AND computation_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
            (measurement["condition_records_json"],)).fetchone()
        if pending_initial is not None:
            raise ValueError("Initial ConditionCheck has a pending computation; measurement remains closing.")
    if measurement["start_json"] is not None:
        for index, check in enumerate(checks):
            if "schedule" not in check:
                continue
            state = _state(db, measurement, "condition", index)
            if state["pending"] is not None:
                raise ValueError("ConditionCheck has a pending computation; measurement remains closing.")
            if check["schedule"].get("at_end", False) and state["final"] is None:
                raise ValueError("Final ConditionCheck has not completed; measurement remains closing.")
    if measurement["context_computation_id"] is None:
        return
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    if "stop" in task and _state(db, measurement, "stop", None)["pending"] is not None:
        raise ValueError("Task.stop has a pending computation; measurement remains closing.")
    reward = task.get("reward")
    if reward is None:
        return
    for decision in reward["recipients"]:
        state = _state(db, measurement, "reward", decision)
        if state["pending"] is not None:
            raise ValueError("Task.reward has a pending computation; measurement remains closing.")
        if reward["schedule"].get("at_end", False) and state["final"] is None:
            raise ValueError("Final Task.reward has not completed; measurement remains closing.")
