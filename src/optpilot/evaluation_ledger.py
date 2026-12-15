"""Durable Evaluation admission records for the trusted execution service.

These APIs record validated intent and admission facts. They do not run a
procedure, create a system, check backend capabilities, or claim that an
Evaluation has executed. The SDK/runtime supplies those checks before admission.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._definition_semantics import validate_runtime_links
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run,
    json_copy, read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction
from .definition_resources import verify_resource
from .definition_store import _read_record
from .definition_validation import require_definition_document


def _view(row):
    result = dict(row)
    result["evaluation"] = result.pop("evaluation_version")
    for field in ("runtime", "resolution", "issues"):
        result[field] = json.loads(result.pop(field + "_json"))
    return result


def _object(value, label):
    value = json_copy(value)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    return value


def _conflict(db, run_id, kind, original, attempted):
    issue = record_issue(db, kind, {"original": original, "attempted": attempted}, evaluation_run_id=run_id)
    return IdentityConflict(f"{kind}: the existing Evaluation identity has different fixed content.", issue_id=issue)


def allocate_evaluation(store, evaluation, runtime, *, run_id=None, at=None):
    """Persist a local launch handle and exact inputs before any external effects.

    Supplying an existing handle is a retry, requiring the same Evaluation and
    RuntimeSettings. Omitting it intentionally creates a new run even for the
    same inputs. Remote launch-response recovery is a separate transport concern.
    """
    runtime = json_copy(runtime)
    require_definition_document(runtime)
    if runtime["kind"] != "RuntimeSettings":
        raise ValueError("Expected a RuntimeSettings definition envelope.")
    text(evaluation, "evaluation")
    run_id = "evaluation-" + uuid4().hex if run_id is None else text(run_id, "evaluation_run_id")
    timestamp = finite_time(at)
    conflict = None
    with database(store) as db, transaction(db):
        existing = db.execute("SELECT * FROM evaluation_runs WHERE id=?", (run_id,)).fetchone()
        requested = {"evaluation": evaluation, "runtime": runtime["spec"]}
        if existing is not None:
            original = {"evaluation": existing["evaluation_version"], "runtime": json.loads(existing["runtime_json"])}
            if encode(original) != encode(requested):
                conflict = _conflict(db, run_id, "launch_identity_conflict", original, requested)
        else:
            document = fixed_definition(db, evaluation, "Evaluation")
            result = validate_runtime_links(
                runtime, document,
                resolve_version=lambda ref: _read_record(db, ref)[1]["document"],
                resolve_resource=lambda resource: verify_resource(db, resource),
            )
            if not result.valid:
                raise ValueError("Invalid Evaluation launch inputs: " + "; ".join(
                    f"{issue.path}: {issue.message}" for issue in result.errors[:8]
                ))
            db.execute(
                """INSERT INTO evaluation_runs(id,evaluation_version,runtime_json,resolution_json,allocated_at)
                   VALUES (?,?,?,'{}',?)""", (run_id, evaluation, encode(runtime["spec"]), timestamp),
            )
        result = _view(get_run(db, run_id))
    if conflict is not None:
        raise conflict
    return result


def read_evaluation(store, run_id):
    """Read saved launch/admission facts without deriving an overall run status."""
    with database(store) as db:
        db.execute("BEGIN")
        return _view(get_run(db, run_id))


def admit_evaluation(store, run_id, *, resolution, procedure_run_id=None, at=None):
    """Record passed startup checks and allocate the procedure's stable identity.

    ``resolution`` is the trusted runtime's fixed execution provenance. This
    ledger records it; backend resolution and capability checks are not executed
    here. No process status is invented before backend evidence arrives.
    """
    resolution = _object(resolution, "resolution")
    if procedure_run_id is not None:
        text(procedure_run_id, "procedure_run_id")
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        run = get_run(db, run_id)
        if run["admitted_at"] is not None:
            actor_id = procedure_run_id or run["procedure_run_id"]
            original = {"procedure_run_id": run["procedure_run_id"], "resolution": json.loads(run["resolution_json"])}
            attempted = {"procedure_run_id": actor_id, "resolution": resolution}
            if encode(original) != encode(attempted):
                conflict = _conflict(db, run_id, "admission_identity_conflict", original, attempted)
        else:
            if run["launch_rejected_at"] is not None:
                raise ValueError("This launch was rejected; allocate a new Evaluation run.")
            if timestamp < run["allocated_at"]:
                raise ValueError("Admission time cannot precede launch allocation.")
            document = fixed_definition(db, run["evaluation_version"], "Evaluation")
            actor_id = procedure_run_id or "actor-" + uuid4().hex
            occupied = db.execute("SELECT * FROM evaluation_actors WHERE run_id=?", (actor_id,)).fetchone()
            if occupied is not None:
                conflict = _conflict(db, run_id, "actor_identity_conflict",
                                     {"actor": actor_id, "evaluation": occupied["evaluation_run_id"]},
                                     {"actor": actor_id, "evaluation": run_id})
            else:
                db.execute(
                    """INSERT INTO evaluation_actors
                       (run_id,evaluation_run_id,role,managed,definition_version,definition_pointer,
                        options_json,resolution_json,admitted_at)
                       VALUES (?,?,'procedure',0,?,'/spec/procedure',?,?,?)""",
                    (actor_id, run_id, run["evaluation_version"], encode(document["spec"]["procedure_options"]),
                     encode(resolution), timestamp),
                )
                db.execute(
                    "UPDATE evaluation_runs SET admitted_at=?,procedure_run_id=?,resolution_json=? WHERE id=?",
                    (timestamp, actor_id, encode(resolution), run_id),
                )
                from ._evaluation_results import _refresh_report_if_supported

                _refresh_report_if_supported(db, run_id, at=timestamp)
        result = _view(get_run(db, run_id))
    if conflict is not None:
        raise conflict
    return result


def reject_evaluation(store, run_id, reason, *, at=None):
    """Persist a startup rejection without starting its admission clock."""
    reason, timestamp, conflict = text(reason, "reason"), finite_time(at), None
    with database(store) as db, transaction(db):
        run = get_run(db, run_id)
        if run["admitted_at"] is not None:
            raise ValueError("An admitted Evaluation cannot be rewritten as a launch rejection.")
        if run["launch_rejected_at"] is not None:
            issue = db.execute(
                """SELECT evidence_blob FROM evaluation_evidence_issues
                   WHERE evaluation_run_id=? AND kind='launch_rejected' ORDER BY rowid LIMIT 1""", (run_id,),
            ).fetchone()
            if issue is None:
                raise ValueError("The rejected launch has no recorded rejection evidence.")
            original = read_json(db, issue[0])
            if original != {"reason": reason}:
                conflict = _conflict(db, run_id, "rejection_identity_conflict", original, {"reason": reason})
        else:
            if timestamp < run["allocated_at"]:
                raise ValueError("Rejection time cannot precede launch allocation.")
            record_issue(db, "launch_rejected", {"reason": reason}, evaluation_run_id=run_id)
            db.execute("UPDATE evaluation_runs SET launch_rejected_at=? WHERE id=?", (timestamp, run_id))
        result = _view(get_run(db, run_id))
    if conflict is not None:
        raise conflict
    return result


def _actor_view(row):
    result = dict(row)
    for field in ("options", "resolution", "state", "finished_candidates"):
        value = result.pop(field + "_json")
        result[field] = None if value is None else json.loads(value)
    return result


def read_actor(store, actor_run_id):
    """Read an actor's bound identity; absence of state is not execution success."""
    with database(store) as db:
        return _actor_view(get_actor(db, actor_run_id))


def record_actor_state(store, actor_run_id, state, *, at=None):
    """Record a trusted ProgramState projection of known backend executions.

    This does not stop linked calls, revoke control, or close a measurement.
    Procedure termination updates report rows; dispatch and cleanup services
    still have to carry out the required shutdown protocol.

    The trusted runtime identifies executions of the program itself in
    execution_ids. Other executions can have causal program_run links (tools or
    physical work) and keep their independent lifetimes.
    """
    from ._evaluation_executions import _read_execution
    from ._evaluation_records import _shape
    from ._evaluation_results import _refresh_report_if_supported

    state = json_copy(state)
    _shape(state, ("status", "uncertainty", "execution_ids", "candidates"), label="ProgramState")
    if state["status"] not in ("submitted", "accepted", "queued", "running", "succeeded", "failed", "cancelled", "rejected"):
        raise ValueError("Unknown ProgramState.status.")
    if type(state["uncertainty"]) is not bool:
        raise ValueError("ProgramState.uncertainty must be a boolean.")
    ids = state["execution_ids"]
    if not isinstance(ids, list) or not ids or any(not isinstance(item, str) or not item for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("ProgramState must identify distinct known backend executions.")
    timestamp, conflict = finite_time(at), None
    terminal = ("succeeded", "failed", "cancelled", "rejected")
    with database(store) as db, transaction(db):
        actor = get_actor(db, actor_run_id)
        if actor["managed"]:
            raise ValueError("A managed identity has no program execution state.")
        candidates = (json.loads(actor["finished_candidates_json"]) if actor["role"] == "generator"
                      and actor["finished_candidates_json"] is not None else None)
        if state["candidates"] != candidates:
            raise ValueError("ProgramState cannot publish or change Candidate Generator's final list.")
        previous = None if actor["state_json"] is None else json.loads(actor["state_json"])
        if previous == state:
            return _actor_view(actor)
        if previous and previous["status"] in terminal and state["status"] != previous["status"]:
            conflict = _conflict(db, actor["evaluation_run_id"], "actor_terminal_conflict", previous, state)
        else:
            executions = []
            for identity in ids:
                execution = _read_execution(db, identity)
                if {"kind": "program_run", "id": actor_run_id} not in execution["links"]:
                    raise ValueError("Program execution must explicitly link this actor.")
                executions.append(execution)
            if previous and not set(previous["execution_ids"]).issubset(ids):
                raise ValueError("ProgramState cannot remove previously recorded execution links.")
            if not any(item["state"]["status"] == state["status"] and item["state"]["uncertainty"] == state["uncertainty"]
                       for item in executions):
                raise ValueError("ProgramState requires matching observed backend status and uncertainty.")
            if state["status"] in terminal and any(item["state"]["status"] not in terminal for item in executions):
                raise ValueError("Program activity cannot end while a listed program execution is still active.")
            if state["status"] in terminal and not state["uncertainty"] and any(item["state"]["uncertainty"] for item in executions):
                raise ValueError("Program activity end remains uncertain until all linked executions are confirmed.")
            if timestamp < max(actor["admitted_at"], *(item["updated_at"] for item in executions)):
                raise ValueError("ProgramState observation precedes its actor or backend evidence.")
            ended = state["status"] in terminal and not state["uncertainty"]
            db.execute("""UPDATE evaluation_actors SET state_json=?,
                       activity_ended_at=CASE WHEN ? THEN COALESCE(activity_ended_at,?) ELSE activity_ended_at END
                       WHERE run_id=?""", (encode(state), ended, timestamp, actor_run_id))
            _refresh_report_if_supported(db, actor["evaluation_run_id"], at=timestamp)
        result = _actor_view(get_actor(db, actor_run_id))
    if conflict is not None:
        raise conflict
    return result


def _candidate_view(db, row):
    result = dict(row)
    result["bindings"] = {
        actor["binding"]: actor["run_id"] for actor in db.execute(
            "SELECT binding,run_id FROM evaluation_actors WHERE candidate_run_id=? ORDER BY binding", (row["id"],)
        )
    }
    return result


def read_candidate_run(store, candidate_run_id):
    with database(store) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (text(candidate_run_id, "candidate_run_id"),)).fetchone()
        if row is None:
            raise ValueError(f"Unknown Candidate run {candidate_run_id!r}.")
        return _candidate_view(db, row)


def _candidate_definition(db, run, participant, candidate):
    """Resolve the registered version or a generator's recorded Candidate."""
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    registered = evaluation["participants"].get(participant)
    if registered is None:
        raise ValueError("Unknown Evaluation participant.")
    definition = fixed_definition(db, registered, ("Candidate", "CandidateGenerator"))
    if definition["kind"] == "Candidate":
        if registered != candidate:
            raise ValueError("A direct participant must use its registered Candidate version.")
        return definition
    from ._evaluation_candidate_selection import _candidate_origin

    if _candidate_origin(db, run, participant, candidate) is None:
        raise ValueError("Generated Candidate has no recorded source for this participant.")
    return fixed_definition(db, candidate, "Candidate")


def admit_candidate(
    store, evaluation_run_id, participant, candidate, task, *, candidate_run_id=None, resolutions=None, at=None,
    _program_budgets=None,
):
    """Persist a participant's Candidate run and every binding identity.

    The execution service calls this after its startup checks. ValueBindings get
    managed identities without processes. ProgramBindings require a configured
    runtime backend and supplied fixed resolution.
    """
    if not isinstance(participant, str):
        raise ValueError("participant must be a string.")
    for label, value in (("evaluation_run_id", evaluation_run_id), ("candidate", candidate), ("task", task)):
        text(value, label)
    identity = "candidate-" + uuid4().hex if candidate_run_id is None else text(candidate_run_id, "candidate_run_id")
    resolutions = _object({} if resolutions is None else resolutions, "binding resolutions")
    for name, resolution in resolutions.items():
        _object(resolution, f"resolution for binding {name!r}")
    program_budgets = _object({} if _program_budgets is None else _program_budgets, "program startup budgets")
    for name, budget in program_budgets.items():
        if not isinstance(budget, dict) or set(budget) != {"actor_id", "input", "prepared"}:
            raise ValueError(f"Invalid lifetime budget for ProgramBinding {name!r}.")
        text(budget["actor_id"], "program actor_id")
    if len({budget["actor_id"] for budget in program_budgets.values()}) != len(program_budgets):
        raise ValueError("Program startup budgets require distinct actor identities.")
    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        existing = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (identity,)).fetchone()
        attempted = {"evaluation_run_id": evaluation_run_id, "participant": participant,
                     "candidate_version": candidate, "task_version": task, "resolutions": resolutions}
        if existing is not None:
            original = {key: existing[key] for key in ("evaluation_run_id", "participant", "candidate_version", "task_version")}
            original["resolutions"] = {
                actor["binding"]: json.loads(actor["resolution_json"]) for actor in db.execute(
                    "SELECT binding,resolution_json FROM evaluation_actors WHERE candidate_run_id=? AND managed=0",
                    (identity,),
                )
            }
            if encode(original) != encode(attempted):
                conflict = _conflict(db, existing["evaluation_run_id"], "candidate_identity_conflict", original, attempted)
            elif program_budgets:
                from ._evaluation_budget_reservations import _reserve_candidate_program_budget

                actors = _candidate_view(db, existing)["bindings"]
                if set(program_budgets) != set(resolutions) or any(actors[name] != budget["actor_id"] for name, budget in program_budgets.items()):
                    raise ValueError("Original Candidate startup budget actor identities differ.")
                for budget in program_budgets.values():
                    _reserve_candidate_program_budget(db, evaluation_run_id, budget["actor_id"], budget["input"], budget["prepared"], timestamp,
                                                      existing_only=True)
        else:
            run = get_run(db, evaluation_run_id)
            if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                raise ValueError("Candidate admission requires an admitted, unsealed Evaluation whose activity has not ended.")
            if timestamp < run["admitted_at"]:
                raise ValueError("Candidate admission cannot precede Evaluation admission.")
            definition = _candidate_definition(db, run, participant, candidate)
            fixed_definition(db, task, "Task")
            chosen = next(((index, item) for index, item in enumerate(definition["spec"]["implementations"])
                           if item["task"] == task), None)
            if chosen is None:
                raise ValueError("Candidate has no implementation for this Task.")
            index, implementation = chosen
            programs = {name for name, binding in implementation["bindings"].items() if binding["kind"] == "program"}
            if set(resolutions) != programs:
                raise ValueError("Supply a fixed resolution for each ProgramBinding and no ValueBinding.")
            if programs:
                from ._docker_execution_contract import EXECUTION_COUNT_METER

                runtime = json.loads(run["runtime_json"])
                backend = runtime["participants"].get(participant, {}).get("candidate")
                if backend not in runtime["backends"]:
                    raise ValueError("ProgramBinding requires this participant's candidate backend.")
                evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
                count_limited = any(limit["meter"] == EXECUTION_COUNT_METER and limit.get("participant") in (None, participant)
                                    for limit in evaluation["budget"]["limits"])
                if (count_limited or program_budgets) and set(program_budgets) != programs:
                    raise ValueError("Lifetime budgets must cover every ProgramBinding admitted by this Candidate startup.")
            elif program_budgets:
                raise ValueError("A managed Candidate has no program startup budgets.")
            db.execute(
                """INSERT INTO evaluation_candidate_runs
                   (id,evaluation_run_id,participant,candidate_version,task_version,created_at)
                   VALUES (?,?,?,?,?,?)""", (identity, evaluation_run_id, participant, candidate, task, timestamp),
            )
            for name, binding in implementation["bindings"].items():
                pointer_name = name.replace("~", "~0").replace("/", "~1")
                managed = binding["kind"] == "value"
                budget = program_budgets.get(name)
                actor_id = "actor-" + uuid4().hex if budget is None else budget["actor_id"]
                db.execute(
                    """INSERT INTO evaluation_actors
                       (run_id,evaluation_run_id,role,managed,participant,candidate_run_id,binding,
                        definition_version,definition_pointer,options_json,resolution_json,admitted_at)
                       VALUES (?,?,'candidate',?,?,?,?,?,?,?,?,?)""",
                    (actor_id, evaluation_run_id, int(managed), participant, identity, name,
                     candidate, f"/spec/implementations/{index}/bindings/{pointer_name}",
                     None if managed else encode(binding["options"]), encode(resolutions.get(name, {})), timestamp),
                )
                if budget is not None:
                    from ._evaluation_budget_reservations import _reserve_candidate_program_budget

                    _reserve_candidate_program_budget(db, evaluation_run_id, actor_id, budget["input"], budget["prepared"], timestamp)
        result = _candidate_view(db, db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (identity,)).fetchone())
    if conflict is not None:
        raise conflict
    return result
