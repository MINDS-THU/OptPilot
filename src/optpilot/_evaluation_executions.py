"""Durable backend preparation, execution observations and confirmed usage.

These trusted ledger APIs never submit, inspect or cancel backend work. The
runtime supplies authenticated backend observations and enforces access policy.
No execution is allocated for a preparation that is not ready.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from functools import lru_cache
from uuid import uuid4

from ._content_identity import canonical_json_bytes, request_digest
from ._definition_semantics import _Checker
from ._evaluation_requests import _read_request
from ._evaluation_store import (
    IdentityConflict, finite_time, get_actor, get_run, json_copy, put_json, read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction
from .definition_resources import verify_resource
from .definition_validation import _embedded_schema_errors, _validator


_STATES = ("submitted", "accepted", "queued", "running", "succeeded", "failed", "cancelled", "rejected")
_TERMINAL = ("succeeded", "failed", "cancelled", "rejected")
_PREPARATIONS = "execution_preparations"
_MAX_CACHED_SCHEMA_BYTES = 32 * 1024


def _shape(value, required, optional=(), label="object"):
    if not isinstance(value, dict) or set(required) - value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError(f"Invalid {label} fields.")


def _strings(value, label):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a string array.")


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{label} must be a finite nonnegative number.")
    finite_time(value)


def _schema(value, label):
    # Only the schema itself is reusable. Bindings and values are checked on
    # every read, even when their schema has already passed the metaschema.
    payload = canonical_json_bytes(value)
    if len(payload) + len(label.encode("utf-8")) <= _MAX_CACHED_SCHEMA_BYTES:
        _check_schema_bytes(payload, label)
    else:
        _check_schema(value, label)


@lru_cache(maxsize=64)
def _check_schema_bytes(payload, label):
    _check_schema(json.loads(payload), label)


def _check_schema(value, label):
    errors = list(_embedded_schema_errors(value))
    if errors:
        raise ValueError(f"{label}: invalid JSON Schema: {errors[0].message}")


def _value(value, schema, label):
    errors = _Checker(None, None).value(value, schema, (), label, label)
    if errors:
        raise ValueError(f"{label}: " + "; ".join(issue.message for issue in errors[:8]))


@lru_cache(maxsize=1)
def _binding_validator():
    return _validator("abstraction-common-v1.schema.json", embedded_schemas=True).evolve(
        schema={"$ref": "https://optpilot.io/schemas/abstraction-common-v1.schema.json#/$defs/BackendBinding"}
    )


def _binding(db, value, description):
    errors = list(_binding_validator().iter_errors(value))
    if errors:
        raise ValueError("Invalid BackendBinding: " + errors[0].message)
    verify_resource(db, value["adapter"]["source"])
    _schema(value["adapter"]["options_schema"], "BackendBinding.adapter.options_schema")
    _value(None, value["adapter"]["options_schema"], "Backend Adapter options")
    _value(value["config"], description["config_schema"], "Backend config")


def _description(value):
    _shape(value, ("backend_id", "config_schema", "input_schema", "request_schema", "result_schema", "tools", "meters"),
           label="BackendDescription")
    text(value["backend_id"], "backend_id")
    for name in ("config_schema", "input_schema", "request_schema", "result_schema"):
        _schema(value[name], name)
    if not isinstance(value["tools"], dict) or not isinstance(value["meters"], dict):
        raise ValueError("Backend tools and meters must be objects.")
    for name, tool in value["tools"].items():
        _shape(tool, ("arguments_schema", "result_schema"), label="ToolDescription")
        for field in ("arguments_schema", "result_schema"):
            _schema(tool[field], f"tools.{name}.{field}")
    for meter in value["meters"].values():
        _shape(meter, ("unit", "enforcement"), label="meter")
        if not isinstance(meter["unit"], str):
            raise ValueError("Meter unit must be a string.")
        _strings(meter["enforcement"], "meter enforcement")
        if any(item not in ("hard", "admission") for item in meter["enforcement"]):
            raise ValueError("Unknown meter enforcement.")


class _ExecutionValidationCache:
    """Successful shared checks for one synchronous, fixed-snapshot audit.

    Only lifecycle._blockers owns this private cache. Its read-only call stack
    never commits, rolls back, yields, or passes the cache to external code;
    it closes the cache in finally before the transaction can end. A connection's
    total_changes is only a write-invalidation signal, not a transaction ID.
    """

    def __init__(self, db):
        self._db = db
        self._changes = db.total_changes
        self._successful = OrderedDict()
        self._closed = False

    def close(self):
        self._successful.clear()
        self._closed = True
        self._db = None

    def _available(self, db):
        if self._closed or db is not self._db or not db.in_transaction:
            self._successful.clear()
            return False
        if self._changes != db.total_changes:
            self._successful.clear()
            self._changes = db.total_changes
        return True

    def _check(self, db, key, validate):
        available = self._available(db)
        if available and key in self._successful:
            self._successful.move_to_end(key)
            return
        changes = db.total_changes
        validate()
        # Validation must finish successfully against the same unmodified
        # snapshot before its result is reusable. Never retain failed checks.
        if available and self._available(db) and changes == db.total_changes:
            self._successful[key] = None
            self._successful.move_to_end(key)
            if len(self._successful) > 256:
                self._successful.popitem(last=False)

    def validate(self, db, binding, description):
        description_key = encode(description)
        self._check(db, ("description", description_key), lambda: _description(description))
        self._check(db, ("binding", encode(binding), description_key),
                    lambda: _binding(db, binding, description))


def _prepared(value):
    _shape(value, ("ready", "issues", "estimates", "versions"), ("request",), "PreparedExecution")
    if type(value["ready"]) is not bool:
        raise ValueError("PreparedExecution.ready must be a boolean.")
    _strings(value["issues"], "Preparation issues")
    _strings(value["versions"], "Preparation versions")
    if value["ready"] != ("request" in value) or (value["ready"] and value["issues"]):
        raise ValueError("Ready preparation requires request and empty issues; non-ready preparation omits request.")
    if not isinstance(value["estimates"], dict):
        raise ValueError("Preparation estimates must be an object.")
    for amount in value["estimates"].values():
        _number(amount, "Preparation estimate")


def _state(value):
    _shape(value, ("status", "uncertainty", "native"), ("backend_execution_id",), "BackendStatus")
    if value["status"] not in _STATES or type(value["uncertainty"]) is not bool:
        raise ValueError("Invalid BackendStatus status or uncertainty.")
    if "backend_execution_id" in value:
        text(value["backend_execution_id"], "backend_execution_id")


def _usage(value):
    _shape(value, ("cost_id", "meter", "amount", "record_ids"), label="UsageRecord")
    text(value["cost_id"], "cost_id")
    if not isinstance(value["meter"], str):
        raise ValueError("Usage meter must be a string.")
    _number(value["amount"], "Usage amount")
    _strings(value["record_ids"], "Usage record_ids")
    for identity in value["record_ids"]:
        text(identity, "record_id")


def _result(value, description):
    _shape(value, ("status", "usage", "issues"), ("value",), "BackendResult")
    if value["status"] not in ("pending", "available", "incomplete", "unavailable"):
        raise ValueError("Invalid BackendResult status.")
    if value["status"] == "available":
        if "value" not in value:
            raise ValueError("Available BackendResult requires value.")
        _value(value["value"], description["result_schema"], "Backend result")
    elif value["status"] in ("pending", "unavailable") and "value" in value:
        raise ValueError("Pending/unavailable BackendResult omits value.")
    _strings(value["issues"], "Result issues")
    if not isinstance(value["usage"], list):
        raise ValueError("Result usage must be an array.")
    for usage in value["usage"]:
        _usage(usage)


def _decoded(value, label):
    try:
        result = json_copy(json.loads(value))
        if encode(result) != value:
            raise ValueError("Stored JSON is not canonical.")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid saved execution {label}: {error}") from error
    return result


def _links(db, links, *, execution_id=None, seen=None):
    if not isinstance(links, list):
        raise ValueError("Record links must be an array.")
    owners, explicit, normalized = set(), set(), []
    seen = set() if seen is None else set(seen)
    for link in links:
        _shape(link, ("kind", "id"), label="RecordLink")
        identity = text(link["id"], "RecordLink.id")
        kind = link["kind"]
        if kind == "evaluation_run":
            get_run(db, identity)
            explicit.add(identity)
        elif kind == "program_run":
            actor = get_actor(db, identity)
            if actor["managed"]:
                raise ValueError("A managed actor is not a program execution.")
            owners.add(actor["evaluation_run_id"])
        elif kind in ("call", "measurement"):
            sql = ("SELECT m.evaluation_run_id FROM evaluation_calls c JOIN evaluation_measurements m "
                   "ON m.measurement_id=c.measurement_id WHERE c.call_id=?") if kind == "call" else (
                   "SELECT evaluation_run_id FROM evaluation_measurements WHERE measurement_id=?")
            row = db.execute(sql, (identity,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown {kind} {identity!r}.")
            owners.add(row[0])
        elif kind == "execution":
            if identity == execution_id:
                raise ValueError("An execution cannot link to itself.")
            row = db.execute("SELECT links_json,cause_journal_id FROM evaluation_executions WHERE execution_id=?",
                             (identity,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown execution {identity!r}.")
            if identity not in seen:
                seen.add(identity)
                _, related = _links(db, _decoded(row["links_json"], "links"), seen=seen)
                owners.update(related)
                if row["cause_journal_id"]:
                    owner = _read_request(db, row["cause_journal_id"])["evaluation_run_id"]
                    if owner:
                        owners.add(owner)
        else:
            raise ValueError("Unknown RecordLink kind.")
        if link not in normalized:
            normalized.append(link)
    if explicit and not owners <= explicit:
        raise ValueError("Record links claim Evaluation owners that disagree with their actual targets.")
    return normalized, owners | explicit


def _owner(db, links, cause_journal_id=None, execution_id=None):
    links, owners = _links(db, links, execution_id=execution_id)
    if cause_journal_id is not None:
        journal = _read_request(db, cause_journal_id)
        owner = journal["evaluation_run_id"]
        if owner is not None:
            if owners and owner not in owners:
                raise ValueError("Execution cause and linked records have different Evaluation owners.")
            owners.add(owner)
    return links, next(iter(owners)) if len(owners) == 1 else None


def _read_execution(db, execution_id, *, validation_cache=None):
    text(execution_id, "execution_id")
    row = db.execute("SELECT * FROM evaluation_executions WHERE execution_id=?", (execution_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown execution {execution_id!r}.")
    value = dict(row)
    for name in ("backend_binding", "backend_description", "prepared", "versions", "state", "result", "links"):
        value[name] = _decoded(value.pop(name + "_json"), name)
    value["input"] = read_json(db, value["input_blob"])
    value["request"] = read_json(db, value["request_blob"])
    if request_digest(value["request"]) != value["request_digest"]:
        raise ValueError("Execution request digest mismatch.")
    if validation_cache is None:
        _description(value["backend_description"])
        _binding(db, value["backend_binding"], value["backend_description"])
    else:
        validation_cache.validate(db, value["backend_binding"], value["backend_description"])
    _prepared(value["prepared"])
    _state(value["state"])
    _result(value["result"], value["backend_description"])
    if (not value["prepared"]["ready"] or value["backend_id"] != value["backend_description"]["backend_id"]
            or encode(value["prepared"]["request"]) != encode(value["request"])
            or value["versions"] != value["prepared"]["versions"]
            or value["backend_execution_id"] != value["state"].get("backend_execution_id")):
        raise ValueError("Execution provenance or backend identity is inconsistent.")
    _owner(db, value["links"], value["cause_journal_id"], execution_id)
    return value


def _attempt(db, operation, evidence, owner):
    db.execute("SAVEPOINT execution_update")
    try:
        result = operation()
    except IdentityConflict as error:
        db.execute("ROLLBACK TO execution_update")
        db.execute("RELEASE execution_update")
        issue = record_issue(db, "identity_conflict", {**evidence, "error": str(error)}, evaluation_run_id=owner)
        return None, IdentityConflict(str(error), issue_id=issue)
    db.execute("RELEASE execution_update")
    return result, None


def _finish(result, error):
    if error is not None:
        raise error
    return result


def record_preparation(store, journal_id, *, step_key, prepared):
    """Freeze one preparation attempt in request progress, without allocating work."""
    text(step_key, "step_key")
    prepared = json_copy(prepared)
    _prepared(prepared)
    with database(store) as db, transaction(db):
        journal = _read_request(db, journal_id)

        def save():
            progress = journal["progress"]
            attempts = progress.setdefault(_PREPARATIONS, {})
            if not isinstance(attempts, dict):
                raise ValueError("Invalid saved preparation progress.")
            if step_key in attempts and encode(attempts[step_key]) != encode(prepared):
                raise IdentityConflict("Preparation step is already bound to different evidence.")
            attempts[step_key] = prepared
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), journal_id))
            return _read_request(db, journal_id)

        result, error = _attempt(db, save, {"journal_id": journal_id, "step_key": step_key, "prepared": prepared},
                                 journal["evaluation_run_id"])
    return _finish(result, error)


def prepare_execution(store, *, submission_id, backend_binding, backend_description, input, prepared, links,
                      cause_journal_id=None, execution_id=None, at=None):
    """Fix ready native submission before effects; exact retries reuse its identity.

    Non-ready attempts belong in record_preparation(). Links can grow later;
    retry-supplied links must already be present, while fixed input, preparation,
    binding, description and cause must remain exact.
    """
    submission_id = text(submission_id, "submission_id")
    if execution_id is not None:
        text(execution_id, "execution_id")
    requested = json_copy({"backend_binding": backend_binding, "backend_description": backend_description,
                           "input": input, "prepared": prepared, "cause_journal_id": cause_journal_id})
    links = json_copy(links)
    _description(requested["backend_description"])
    _prepared(requested["prepared"])
    if not requested["prepared"]["ready"]:
        raise ValueError("Preparation is not ready; retain its evidence in the request journal.")
    timestamp = finite_time(at)
    backend_id = requested["backend_description"]["backend_id"]
    with database(store) as db, transaction(db):
        row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                         (backend_id, submission_id)).fetchone()
        old = None if row is None else _read_execution(db, row[0])
        known = old
        if known is None and execution_id is not None and db.execute(
                "SELECT 1 FROM evaluation_executions WHERE execution_id=?", (execution_id,)).fetchone():
            known = _read_execution(db, execution_id)
        owner = None if known is None else _owner(db, known["links"], known["cause_journal_id"], known["execution_id"])[1]

        def save():
            if old is not None:
                if (any(encode(old[key]) != encode(value) for key, value in requested.items())
                        or (execution_id is not None and execution_id != old["execution_id"])
                        or not isinstance(links, list) or any(link not in old["links"] for link in links)):
                    raise IdentityConflict("Backend submission is already bound to different immutable content.")
                return old
            identity = execution_id or "execution-" + uuid4().hex
            if known is not None:
                raise IdentityConflict("Execution identity is already in use.")
            description, binding, ready = (requested[key] for key in ("backend_description", "backend_binding", "prepared"))
            _binding(db, binding, description)
            _value(requested["input"], description["input_schema"], "Backend input")
            _value(ready["request"], description["request_schema"], "Native request")
            if any(meter not in description["meters"] and meter != "wall_time_seconds" for meter in ready["estimates"]):
                raise ValueError("Preparation estimates contain an unregistered meter.")
            normalized, _ = _owner(db, links, cause_journal_id, identity)
            _, owners = _links(db, normalized)
            if cause_journal_id is not None:
                cause_owner = _read_request(db, cause_journal_id)["evaluation_run_id"]
                if cause_owner is not None:
                    owners.add(cause_owner)
            for run_id in owners:
                run = get_run(db, run_id)
                if run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                    raise ValueError("Evaluation activity has ended; new backend execution allocation is forbidden.")
            if cause_journal_id is not None and timestamp < _read_request(db, cause_journal_id)["accepted_at"]:
                raise ValueError("Execution creation cannot precede its journaled cause.")
            from ._evaluation_budget_reservations import _require_reserved_execution

            _require_reserved_execution(db, {**requested, "submission_id": submission_id, "execution_id": identity,
                "links": normalized, "versions": ready["versions"]}, owners, timestamp)
            state = {"status": "submitted", "uncertainty": True, "native": None}
            result = {"status": "pending", "usage": [], "issues": []}
            db.execute("""INSERT INTO evaluation_executions
                (execution_id,backend_id,submission_id,backend_binding_json,backend_description_json,input_blob,
                 prepared_json,request_blob,request_digest,versions_json,state_json,result_json,links_json,
                 cause_journal_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (identity, backend_id, submission_id, encode(binding), encode(description),
                        put_json(db, requested["input"]), encode(ready), put_json(db, ready["request"]),
                        request_digest(ready["request"]), encode(ready["versions"]), encode(state), encode(result),
                        encode(normalized), cause_journal_id, timestamp, timestamp))
            return _read_execution(db, identity)

        result, error = _attempt(db, save, {"backend_id": backend_id, "submission_id": submission_id,
                                           "attempted": requested, "links": links}, owner)
    return _finish(result, error)


def _save_usage(db, execution, records, at):
    description = execution["backend_description"]
    for usage in records:
        _usage(usage)
        if usage["meter"] not in description["meters"]:
            raise ValueError("Usage refers to an unregistered backend meter.")
        for identity in usage["record_ids"]:
            row = db.execute("SELECT envelope_blob FROM evaluation_message_records WHERE record_id=?", (identity,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown usage evidence record {identity!r}.")
            read_json(db, row[0])
        old = db.execute("SELECT * FROM evaluation_usage WHERE cost_id=?", (usage["cost_id"],)).fetchone()
        if old is not None:
            original = _decoded(old["usage_json"], "usage")
            if request_digest(original) != old["content_digest"]:
                raise ValueError("Saved usage digest mismatch.")
            if encode(original) != encode(usage):
                raise IdentityConflict("Cost identity is already bound to different usage.")
            first = db.execute("SELECT backend_description_json FROM evaluation_executions WHERE execution_id=?",
                               (old["first_reporting_execution_id"],)).fetchone()
            first_description = _decoded(first[0], "backend description")
            if first_description["meters"][usage["meter"]]["unit"] != description["meters"][usage["meter"]]["unit"]:
                raise IdentityConflict("Cost identity has conflicting meter units.")
        else:
            db.execute("INSERT INTO evaluation_usage VALUES (?,?,?,?,?)",
                       (usage["cost_id"], encode(usage), request_digest(usage), execution["execution_id"], at))


def _merge_usage(old, new):
    result, by_id = [], {}
    for item in old + new:
        if item["cost_id"] in by_id:
            if encode(by_id[item["cost_id"]]) != encode(item):
                raise IdentityConflict("Cost identity is already bound to different usage.")
        else:
            result.append(item)
            by_id[item["cost_id"]] = item
    return result


def _merged_state(old, new):
    if new is None:
        return old
    _state(new)
    native_id = old.get("backend_execution_id")
    if native_id is not None:
        if new.get("backend_execution_id", native_id) != native_id:
            raise IdentityConflict("Backend execution identity is already fixed.")
        new["backend_execution_id"] = native_id
    if old["status"] in _TERMINAL and new["status"] != old["status"]:
        if new["status"] in _TERMINAL:
            raise IdentityConflict("Confirmed terminal execution status cannot change.")
        return old  # A delayed preterminal observation cannot erase the terminal fact.
    if new["uncertainty"] and new["status"] != old["status"]:
        raise ValueError("An uncertain observation must retain the last confirmed execution status.")
    return new


def update_execution(store, execution_id, *, state=None, result=None, at=None):
    """Record backend observations while retaining terminal facts and known data.

    Physical completion and result availability are independent. A later failed
    read cannot erase an acquired value or confirmed usage. Same-native-ID
    records remain separate submissions; only cost_id deduplicates consumption.
    """
    state, result, timestamp = json_copy(state), json_copy(result), finite_time(at)
    with database(store) as db, transaction(db):
        old = _read_execution(db, execution_id)
        _, owner = _owner(db, old["links"], old["cause_journal_id"], execution_id)

        def update():
            if timestamp < old["updated_at"]:
                raise ValueError("Execution update time cannot move backwards.")
            current_state = _merged_state(old["state"], state)
            if result is not None:
                _result(result, old["backend_description"])
            current_result = old["result"] if result is None else dict(result)
            _result(current_result, old["backend_description"])
            if result is not None:
                previous = old["result"]
                if previous["status"] == "available":
                    if current_result["status"] == "available" and encode(previous["value"]) != encode(current_result["value"]):
                        raise IdentityConflict("Confirmed available result value cannot change.")
                    current_result.update(status="available", value=previous["value"])
                elif "value" in previous and current_result["status"] in ("pending", "unavailable"):
                    current_result.update(status="incomplete", value=previous["value"])
                current_result["usage"] = _merge_usage(previous["usage"], current_result["usage"])
            _save_usage(db, old, current_result["usage"], timestamp)
            db.execute("""UPDATE evaluation_executions SET backend_execution_id=?,state_json=?,result_json=?,updated_at=?
                WHERE execution_id=?""", (current_state.get("backend_execution_id"), encode(current_state),
                                          encode(current_result), timestamp, execution_id))
            return _read_execution(db, execution_id)

        value, error = _attempt(db, update, {"execution_id": execution_id, "state": state, "result": result}, owner)
    return _finish(value, error)


def record_usage(store, execution_id, usage, *, at=None):
    """Record one immutable globally deduplicated increment in its execution."""
    usage, timestamp = json_copy(usage), finite_time(at)
    _usage(usage)
    with database(store) as db, transaction(db):
        old = _read_execution(db, execution_id)
        _, owner = _owner(db, old["links"], old["cause_journal_id"], execution_id)

        def save():
            if timestamp < old["updated_at"]:
                raise ValueError("Execution update time cannot move backwards.")
            _save_usage(db, old, [usage], timestamp)
            result = {**old["result"], "usage": _merge_usage(old["result"]["usage"], [usage])}
            db.execute("UPDATE evaluation_executions SET result_json=?,updated_at=? WHERE execution_id=?",
                       (encode(result), timestamp, execution_id))
            return _read_execution(db, execution_id)

        value, error = _attempt(db, save, {"execution_id": execution_id, "usage": usage}, owner)
    return _finish(value, error)


def add_execution_links(store, execution_id, links, *, at=None):
    """Append verified relationships; explicit Evaluation claims must match targets.

    Child links alone derive their owners. Shared execution may have multiple
    owners, and its usage remains global rather than copied per Evaluation.
    """
    links, timestamp = json_copy(links), finite_time(at)
    if not isinstance(links, list):
        raise ValueError("Record links must be an array.")
    with database(store) as db, transaction(db):
        old = _read_execution(db, execution_id)
        if timestamp < old["updated_at"]:
            raise ValueError("Execution update time cannot move backwards.")
        normalized, _ = _owner(db, old["links"] + links, old["cause_journal_id"], execution_id)
        db.execute("UPDATE evaluation_executions SET links_json=?,updated_at=? WHERE execution_id=?",
                   (encode(normalized), timestamp, execution_id))
        if normalized != old["links"]:
            from ._evaluation_budget_reservations import _check_linked_execution_budgets

            _check_linked_execution_budgets(db, execution_id, timestamp)
        return _read_execution(db, execution_id)


def read_execution(store, execution_id):
    """Read verified saved state, with indexed native-ID relationships made visible."""
    with database(store) as db:
        db.execute("BEGIN")
        result = _read_execution(db, execution_id)
        result["related_execution_ids"] = [] if result["backend_execution_id"] is None else [row[0] for row in db.execute(
            "SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND backend_execution_id=? "
            "AND execution_id<>? ORDER BY execution_id",
            (result["backend_id"], result["backend_execution_id"], execution_id),
        )]
        return result


def record_execution_use(store, measurement_id, execution_id, *, start, end=None, coordinator_id, at=None):
    """Record explicit actual use of an execution by one measurement.

    The trusted coordinator supplies observed use boundaries. Starting use can
    precede handing a prepared request to the Backend; it is not a claim about
    physical execution start or acceptance. Neither execution.created_at/state
    timestamps, measurement boundaries nor a RecordLink imply this interval.
    An interrupted controller leaves the original interval open until recovery
    supplies its actual end. Preparation/late work may lie outside start/end of
    the measurement itself, and a shared execution may serve many measurements.

    The pair (execution_id, start) identifies one use interval. End is write-once;
    omitting end on a retry never reopens a closed interval. A subsequent interval
    for the same execution must follow its prior closed interval. Other execution
    intervals may overlap. Exact retries remain readable after Evaluation seal.

    Acquire a fresh coordinator boundary in one read snapshot using the system's
    current last_position, current finite wall time, and system_time:null unless
    a fresh authoritative system clock was actually observed. Never combine a
    stale Adapter system_time with a newly read Core position.
    """
    with database(store) as db, transaction(db):
        value, error = _record_execution_use(db, measurement_id, execution_id, start=start, end=end,
                                             coordinator_id=coordinator_id, at=at)
    return _finish(value, error)


def _record_execution_use(db, measurement_id, execution_id, *, start, end=None, coordinator_id, at=None,
                          include_measurement=True, verified_execution=None):
    """Record use, optionally reusing the execution verified in this transaction."""
    from ._evaluation_measurements import _execution_use_rows, _get_measurement, _known_boundary, _measurement_view
    from ._evaluation_records import _guard

    start, end = json_copy(start), json_copy(end)
    timestamp = finite_time(at)
    measurement = _get_measurement(db, measurement_id)
    _guard(db, coordinator_id, measurement["system_id"])
    execution = verified_execution if verified_execution is not None else _read_execution(db, execution_id)
    if execution["execution_id"] != execution_id:
        raise ValueError("Execution use differs from the verified execution.")
    if {"kind": "measurement", "id": measurement_id} not in execution["links"]:
        raise ValueError("Execution use requires an explicit link to this measurement.")
    start = _known_boundary(db, measurement, start)
    if end is not None:
        end = _known_boundary(db, measurement, end)
        if end["position"] < start["position"] or end["wall_time"] < start["wall_time"]:
            raise ValueError("Execution use end cannot precede its actual start boundary.")
    uses = {}
    for row in _execution_use_rows(db, measurement_id, execution_id=execution_id):
        use = _decoded(row["use_json"], "measurement execution use")
        _shape(use, ("execution_id", "start"), ("end",), "execution use")
        text(use["execution_id"], "execution_id")
        _known_boundary(db, measurement, use["start"])
        if "end" in use:
            _known_boundary(db, measurement, use["end"])
            if use["end"]["position"] < use["start"]["position"] or use["end"]["wall_time"] < use["start"]["wall_time"]:
                raise ValueError("Saved execution use has a reversed interval.")
        uses[row["ordinal"]] = use
    matching = [ordinal for ordinal, use in uses.items() if use["start"] == start]
    if len(matching) > 1:
        raise ValueError("Saved execution use repeats one interval identity.")

    def save():
        ordinal = matching[0] if matching else None
        existing = uses.get(ordinal)
        if existing is not None and (end is None or existing.get("end") == end):
            return _measurement_view(db, measurement) if include_measurement else None
        if existing is not None and "end" in existing:
            raise IdentityConflict("Execution use end is already fixed to a different boundary.")
        if existing is None and any("end" not in use for use in uses.values()):
            raise IdentityConflict("Execution use start is already fixed for an open interval; recover that interval.")
        if existing is None and any(start["position"] < use["end"]["position"] or
                                    start["wall_time"] < use["end"]["wall_time"] for use in uses.values()):
            raise ValueError("A new use of this execution must follow its prior actual-use intervals.")
        run = get_run(db, measurement["evaluation_run_id"])
        if run["sealed_at"] is not None:
            raise ValueError("A sealed Evaluation cannot acquire new execution-use facts.")
        if existing is None and run["activity_ended_at"] is not None:
            raise ValueError("Evaluation activity has ended; no new execution-use interval can start.")
        if start["wall_time"] < max(measurement["created_at"], execution["created_at"]):
            raise ValueError("Execution use cannot precede measurement/execution admission.")
        if timestamp < max(measurement["updated_at"], execution["updated_at"], start["wall_time"],
                           start["wall_time"] if end is None else end["wall_time"]):
            raise ValueError("Execution-use observation cannot precede its boundary or saved prerequisites.")
        if existing is None:
            new_use = {"execution_id": execution_id, "start": start, **({"end": end} if end is not None else {})}
            db.execute("""INSERT INTO evaluation_execution_uses (measurement_id,ordinal,execution_id,use_json)
                SELECT ?,COALESCE(MAX(ordinal)+1,0),?,? FROM evaluation_execution_uses WHERE measurement_id=?""",
                (measurement_id, execution_id, encode(new_use), measurement_id))
        else:
            existing["end"] = end
            db.execute("UPDATE evaluation_execution_uses SET use_json=? WHERE measurement_id=? AND ordinal=?",
                       (encode(existing), measurement_id, ordinal))
        db.execute("UPDATE evaluation_measurements SET updated_at=? WHERE measurement_id=?", (timestamp, measurement_id))
        return _measurement_view(db, _get_measurement(db, measurement_id)) if include_measurement else None

    return _attempt(db, save, {"measurement_id": measurement_id, "execution_id": execution_id,
                                     "start": start, "end": end}, measurement["evaluation_run_id"])
