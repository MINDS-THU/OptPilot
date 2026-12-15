"""Measurement-owned background actor admission and startup/hand-off proof."""

import json
from uuid import uuid4

from ._evaluation_computations import _escape
from ._evaluation_lifecycle import _program_inactive
from ._evaluation_measurements import _at_least, _function_input, _get_measurement, _task
from ._evaluation_records import _guard, _require_value
from ._evaluation_store import get_actor, get_run, finite_time, put_json
from ._experiment_store import database, encode, transaction


def _pointer(name):
    return "/spec/background/programs/" + _escape(name)


def _cause(measurement_id, name):
    return f"measurement:{measurement_id}:background_context:{name}"


def _allocate_programs(db, measurement, instance, control, resolutions, journal_id, at):
    programs = instance["background"]["programs"]
    if not isinstance(resolutions, dict) or set(resolutions) != set(programs):
        raise ValueError("BackgroundPrograms require fixed trusted runtime resolutions before measurement admission.")
    run = get_run(db, measurement["evaluation_run_id"])
    provider = json.loads(run["resolution_json"]).get("interaction", {}).get("background_provider")
    if not isinstance(provider, dict) or set(provider) != {"backend_binding", "backend_description"}:
        raise ValueError("BackgroundPrograms require the Evaluation's frozen trusted provider.")
    for name, program in programs.items():
        resolution = resolutions[name]
        if (not isinstance(resolution, dict) or resolution.get("background_program") != name
                or resolution.get("service_journal_id") != journal_id
                or any(encode(resolution.get(key)) != encode(value) for key, value in provider.items())
                or encode(resolution.get("program")) != encode(program["program"])
                or encode(resolution.get("options")) != encode(program["options"])):
            raise ValueError("Background resolution differs from its fixed measurement and declaration.")
        actor_id = "background-" + uuid4().hex
        db.execute("""INSERT INTO evaluation_actors
            (run_id,evaluation_run_id,role,managed,participant,binding,measurement_id,definition_version,
             definition_pointer,options_json,resolution_json,admitted_at)
            VALUES (?,?,'background',0,?,?,?,?,?,?,?,?)""",
                   (actor_id, measurement["evaluation_run_id"], measurement["participant"], name,
                    measurement["measurement_id"], measurement["task_instance_version"], _pointer(name),
                    encode(program["options"]), encode(resolution), at))
        key = "background:" + name
        db.execute("""INSERT INTO evaluation_control_assignments
            (assignment_id,measurement_id,source_key,actor_run_id,active,control_blob,granted_scope_json)
            VALUES (?,?,?,?,0,?,?)""",
                   ("assignment-" + uuid4().hex, measurement["measurement_id"], key, actor_id,
                    put_json(db, control.get(key)), encode({"task": instance["task"], "decisions": ["background"]})))


def _assignments(db, measurement):
    return {row["source_key"].removeprefix("background:"): row for row in db.execute(
        """SELECT * FROM evaluation_control_assignments WHERE measurement_id=? AND source_key LIKE 'background:%'
           ORDER BY rowid""", (measurement["measurement_id"],))}


def _contexts(db, measurement, at):
    instance, _ = _task(db, measurement)
    contexts = {}
    for name, program in instance["background"]["programs"].items():
        row = db.execute("""SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=?
            AND purpose='background_context' AND cause_key=?""",
                         (measurement["evaluation_run_id"], _cause(measurement["measurement_id"], name))).fetchone()
        if row is None:
            raise ValueError("Every BackgroundProgram needs its own completed context proof.")
        proof, boundary, output = _function_input(db, row["computation_id"], measurement,
            owner=measurement["task_instance_version"], pointer=_pointer(name) + "/context/project",
            sources=program["context"]["sources"], start=None, end=None)
        if proof["finished_at"] > at:
            raise ValueError("Background activation cannot precede its completed context proof.")
        _require_value(output, program["context"]["schema"], "BackgroundProgram.context output")
        contexts[name] = (output, boundary)
    return contexts


def start_background_programs(store, measurement_id, *, coordinator_id, at=None):
    """Append every startup envelope together after all contexts and controls pass."""
    from ._evaluation_program_messages import _append_program_message

    at = finite_time(at)
    with database(store) as db, transaction(db):
        measurement = _get_measurement(db, measurement_id)
        _guard(db, coordinator_id, measurement["system_id"])
        if measurement["status"] != "preparing":
            return False
        contexts = _contexts(db, measurement, at)
        assignments = _assignments(db, measurement)
        if set(contexts) != set(assignments):
            raise ValueError("BackgroundProgram control assignments are incomplete.")
        for name, (context, _) in contexts.items():
            actor_id = assignments[name]["actor_run_id"]
            _, conflict = _append_program_message(db, actor_id, "background-started:" + measurement_id,
                {"type": "background_started", "measurement_id": measurement_id, "context": context}, at=at,
                background_start=True)
            if conflict is not None:
                raise conflict
        return True


def _require_background_started(db, measurement, boundary, at):
    assignments = _assignments(db, measurement)
    if not assignments:
        return
    for name, (_, observed) in _contexts(db, measurement, at).items():
        joined = db.execute("""SELECT first_recorded_at FROM evaluation_program_messages
            WHERE actor_run_id=? AND direction='outbound' AND message_id=?""",
            (assignments[name]["actor_run_id"], "background-started:" + measurement["measurement_id"])).fetchone()
        if joined is None:
            raise ValueError("Every BackgroundProgram must open its own measurement interaction before start.")
        if joined["first_recorded_at"] > boundary["wall_time"]:
            raise ValueError("Measurement start cannot precede BackgroundProgram activation.")
        _at_least(boundary, observed, "Measurement start after BackgroundProgram context")


def _require_background_ended(db, measurement):
    from ._evaluation_measurements import _execution_use_rows
    from ._evaluation_program_messages import _has_measurement_started

    assignments = _assignments(db, measurement)
    for row in assignments.values():
        actor_id = row["actor_run_id"]
        if not _program_inactive(db, get_actor(db, actor_id)):
            raise ValueError("BackgroundProgram shutdown is not confirmed; measurement remains closing.")
        if _has_measurement_started(db, actor_id, measurement["measurement_id"]) and not db.execute(
                """SELECT 1 FROM evaluation_program_messages
                   WHERE actor_run_id=? AND direction='outbound' AND message_id=?""",
                (actor_id, "background-ended:" + measurement["measurement_id"])).fetchone():
            raise ValueError("Started BackgroundProgram lacks its confirmed hand-off notice.")
    if assignments:
        actors = {row["actor_run_id"] for row in assignments.values()}
        for saved in _execution_use_rows(db, measurement["measurement_id"]):
            use = json.loads(saved["use_json"])
            if "end" in use:
                continue
            row = db.execute("SELECT links_json FROM evaluation_executions WHERE execution_id=?", (use["execution_id"],)).fetchone()
            if row and any(item["kind"] == "program_run" and item["id"] in actors for item in json.loads(row[0])):
                raise ValueError("BackgroundProgram execution use remains open.")
