"""Derive an independent interaction from the verified start of one measurement."""

from importlib.metadata import PackageNotFoundError
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from ._content_identity import canonical_json_bytes, request_digest
from ._evaluation_advances import _exact_clock_enabled, _exact_clock_poll, _validated_system_advance
from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _boundary, _connection, _request, _verified_callback_binding
from ._evaluation_requests import _read_request
from ._evaluation_schedules import _clock_threshold, _state as _schedule_state, _system_stop
from ._evaluation_store import fixed_definition, read_json, text
from ._experiment_store import read_database
from ._local_interaction import _CAPS, candidate_options
from .definition_resources import freeze_directory, verify_resource
from .definition_store import register_definition
from .definition_validation import DEFINITION_SCHEMA
from .evaluation_queries import _evaluation_report
from .local_evaluation import _directory
from .sdk.protocol import _validator


_VERSION = "optpilot.measurement-rerun.v1"
_INITIAL_BYTES = 16 * 1024
_OPTIONS_BYTES = 32 * 1024
# These services have to be supported by the existing Evaluation permissions.
SERVICES = frozenset({"open_system", "start_candidate", "measure", "get_measurement", "list_requests",
                      "advance_system", "score", "close_candidate", "close_system"})


class _Unavailable(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Unavailable(reason)


def _is_sha256(value, *, prefix=""):
    return isinstance(value, str) and re.fullmatch(prefix + "[0-9a-f]{64}", value) is not None


def _docker_declaration(binding, *, candidate=False):
    reason = "unsupported_runtime"
    fields = _CAPS if candidate else {"timeoutSeconds": "timeout_seconds", "maxOutputBytes": "max_output_bytes"}
    module = "optpilot.candidate_runtime" if candidate else "optpilot.docker_execution_backend"
    required = {"image_id", "state_dir", "resource_store", "docker_command", *fields.values()}
    if not candidate:
        required.add("enable_score_inputs")
    _require(isinstance(binding, dict) and binding.get("credentials") == {}, reason)
    adapter, config = binding.get("adapter"), binding.get("config")
    command = adapter.get("command") if isinstance(adapter, dict) else None
    _require(isinstance(command, list) and command[1:] == ["-m", module]
             and isinstance(config, dict) and required <= config.keys()
             and not config.keys() - required - {"native_engine_reads"}
             and _is_sha256(config["image_id"], prefix="sha256:")
             and (candidate or config["enable_score_inputs"] is True)
             and type(config.get("native_engine_reads", False)) is bool, reason)
    result = {"imageId": config["image_id"], **{key: config[field] for key, field in fields.items()}}
    if config.get("native_engine_reads"):
        result["nativeEngineReads"] = True
    # Portability is checked separately against the current local executable.
    timeout = result["timeoutSeconds"]
    _require(type(timeout) in (int, float) and 0 < timeout <= (86400 if candidate else 3600), reason)
    bounds = ({"maxLineBytes": (256, 1048576), "maxStderrBytes": (256, 262144),
               "maxMessages": (1, 100000), "maxJournalBytes": (1024, 67108864)}
              if candidate else {"maxOutputBytes": (256, 262144)})
    _require(all(type(result[key]) is int and minimum <= result[key] <= maximum
                 for key, (minimum, maximum) in bounds.items()), reason)
    return result


def _simcraft_binding(db, program, host):
    reason = "unsupported_environment"
    _require(program.get("command") == ["python", "provider.py"]
             and program.get("options_schema") == {"type": "null"}
             and program["source"]["class"] == "Directory"
             and host.get("program") == program, reason)
    manifest = verify_resource(db, program["source"])
    files = {entry["path"]: entry["blob"] for entry in manifest["entries"] if entry["kind"] == "file"}
    _require({"provider.py", "binding.json", "project/workbench.json"} <= files.keys(), reason)

    def read(name):
        return verify_resource(db, {"class": "File", "ref": files[name]})

    _require(read("provider.py") == b"from optpilot._simcraft_project import serve\nraise SystemExit(serve())\n", reason)
    try:
        pinned = json.loads(read("binding.json"))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise _Unavailable(reason) from error
    _require(isinstance(pinned, dict) and set(pinned) == {"simcraft", "contract_sha256"}, reason)
    sdk = pinned["simcraft"]
    _require(isinstance(sdk, dict) and set(sdk) == {"version", "sha256"}
             and isinstance(sdk["version"], str) and 0 < len(sdk["version"]) <= 100
             and _is_sha256(sdk["sha256"]) and _is_sha256(pinned["contract_sha256"]), reason)
    dependencies = host.get("interpreter", {}).get("dependencies", {})
    _require(dependencies.get("simcraft-worlds") == sdk["version"], reason)
    return sdk


def _start_evidence(db, m, connection, env, host, start, end):
    start_reason = "unrestorable_start"
    _require(start.get("system_time") == 0 and _exact_clock_enabled(connection, env), start_reason)
    opened = _request(db, connection["open_journal_id"], "open")
    session = json.loads(connection["session_json"])
    original = _verified_callback_binding(opened)
    initial = read_json(db, connection["initial_blob"])
    events = json.loads(connection["events_json"])
    _require(original == json.loads(connection["resolution_json"])
             and original["deployment"] == host
             and opened["evaluation_run_id"] == m["evaluation_run_id"]
             and opened["environment_version"] == m["environment_version"]
             and opened["terminal"]["value"] == session, start_reason)
    _require(session["connection_id"] == m["connection_id"] and session["system_id"] == m["system_id"]
             and opened["params"] == {"mode": "create", "config": env["config"], "initial": initial, "events": events}
             and session["boundary"]["system_time"] == 0 and session["boundary"]["position"] <= start["position"]
             and opened["terminal_at"] <= start["wall_time"], start_reason)
    _require(_exact_clock_poll(db, m["connection_id"], start, session["coordinator_id"]) == start, start_reason)
    # An opening poll can record a pending decision at time zero. Rule out
    # model changes (even at the same simulated time), overlapping activity,
    # previous use of this Candidate run and joins to this system.
    _require(db.execute("""SELECT 1 FROM evaluation_connections WHERE system_id=? AND connection_id<>?""",
                        (m["system_id"], m["connection_id"])).fetchone() is None, start_reason)
    _require(db.execute("""SELECT 1 FROM evaluation_requests
        WHERE channel='adapter' AND connection_id=?
        AND method IN ('advance','submit_call','cancel_call','close','extension')
        AND accepted_at<=? LIMIT 1""", (m["connection_id"], start["wall_time"])).fetchone() is None, start_reason)
    _require(db.execute("""SELECT 1 FROM evaluation_measurements x JOIN evaluation_connections c
        ON c.connection_id=x.connection_id WHERE x.measurement_id<>?
        AND (c.system_id=? AND x.created_at<=? OR x.candidate_run_id=? AND x.created_at<=?) LIMIT 1""",
        (m["measurement_id"], m["system_id"], end["wall_time"], m["candidate_run_id"], end["wall_time"])
    ).fetchone() is None, start_reason)
    return initial, events, opened["content_digest"]


def _selection(db, evaluation_version, run_id, revision, measurement_id):
    from .evaluation_simulation import _report_assignment

    response = _evaluation_report(db, evaluation_version, run_id, revision=revision)
    _require(response["status"] != "too_large", "too_large")
    assignment = _report_assignment(response["report"], measurement_id)
    m = _get_measurement(db, measurement_id)
    if (m["evaluation_run_id"] != run_id or m["participant"] != assignment["participant"]
            or m["task_instance_version"] != assignment["instance"] or m["candidate_version"] not in assignment["candidates"]):
        raise ValueError("Measurement does not match the report assignment.")
    run = db.execute("SELECT * FROM evaluation_runs WHERE id=?", (run_id,)).fetchone()
    _require(run["sealed_at"] is not None and revision == run["report_revision"], "source_run_unsealed")
    _require(m["status"] == "completed" and m["start_json"] and m["end_json"], "incomplete_measurement")
    return m, run


def _plan(db, evaluation_version, run_id, revision, measurement_id):
    text(measurement_id, "measurement_id")
    m, run = _selection(db, evaluation_version, run_id, revision, measurement_id)
    evaluation = fixed_definition(db, evaluation_version, "Evaluation")["spec"]
    environment_ref, instance_ref, candidate_ref, participant = (m[key] for key in
        ("environment_version", "task_instance_version", "candidate_version", "participant"))
    env = fixed_definition(db, environment_ref, "Environment")["spec"]
    _require(env["mode"] == "create" and not env["backends"] and not env["config"], "unsupported_environment")
    names = [key for key, value in evaluation["environments"].items() if value == environment_ref]
    _require(len(names) == 1 and 0 < len(names[0]) <= 2048, "unsupported_environment")
    environment = names[0]
    _require(m["purpose"] == "final" and not evaluation["trials"] and not evaluation["budget"]["limits"]
             and evaluation["participants"].get(participant) == candidate_ref, "unsupported_measurement")
    _require(any(a["participant"] == participant and instance_ref in a["instances"]
                 for a in evaluation["assignments"]), "unsupported_measurement")
    instance = fixed_definition(db, instance_ref, "TaskInstance")["spec"]
    task_ref = instance["task"]
    task = fixed_definition(db, task_ref, "Task")["spec"]
    candidate = fixed_definition(db, candidate_ref, "Candidate")["spec"]
    _require(not any(instance["background"].values()) and "stop" in task and _system_stop(task) is not None
             and _clock_threshold(task["stop"]) is not None and m["closing_reason"] == "task_stop",
             "unsupported_measurement")
    candidate_run = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (m["candidate_run_id"],)).fetchone()
    _require(candidate_run is not None and candidate_run["evaluation_run_id"] == run_id
             and candidate_run["candidate_version"] == candidate_ref and candidate_run["task_version"] == task_ref
             and candidate_run["participant"] == participant, "unsupported_measurement")
    connection = _connection(db, m["connection_id"])
    _require(connection["evaluation_run_id"] == run_id, "unrestorable_start")

    resolution = json.loads(run["resolution_json"])
    interaction = resolution.get("interaction")
    _require(isinstance(interaction, dict) and "tools" not in resolution
             and not ({"shared_host", "background_provider", "generator_providers"} & interaction.keys())
             and isinstance(interaction.get("host"), dict), "unsupported_runtime")
    host = interaction["host"]
    _require(host.get("format") == "optpilot.callback-adapter-host.v1" and host.get("environment_version") == environment_ref,
             "unsupported_environment")
    sdk = _simcraft_binding(db, env["implementation"], host)
    functions = _docker_declaration(interaction.get("function_backend"))
    runtime = json.loads(run["runtime_json"])
    selected = runtime["participants"].get(participant, {})
    uses_program = any(binding["kind"] == "program" for impl in candidate["implementations"]
                       for binding in impl["bindings"].values())
    candidate_docker = None
    if uses_program:
        _require(set(selected) == {"candidate"}
                 and runtime["backends"].get(selected["candidate"]) == interaction.get("candidate_backend"),
                 "unsupported_runtime")
        candidate_docker = _docker_declaration(interaction.get("candidate_backend"), candidate=True)
    else:
        _require(not selected, "unsupported_runtime")
    deployment = {"initializationSchema": host["initialization_schema"], "functions": functions,
                  **({"candidate": candidate_docker} if candidate_docker is not None else {})}

    start, end = (json.loads(m[key]) for key in ("start_json", "end_json"))
    _boundary(start)
    _boundary(end)
    _require(type(end["system_time"]) in (int, float) and math.isfinite(end["system_time"])
             and end["system_time"] > 0 and end["position"] >= start["position"]
             and end["wall_time"] >= start["wall_time"], "unsupported_measurement")
    initial, events, open_digest = _start_evidence(db, m, connection, env, host, start, end)
    _require(len(canonical_json_bytes(initial)) <= _INITIAL_BYTES, "too_large")
    _validator(deployment["initializationSchema"]).validate(initial)
    stopped = _schedule_state(db, m, "stop", None)["last_regular"]
    _require(stopped is not None and stopped["outcome"] == "stop", "unsupported_measurement")
    proof = stopped["proof"]
    advance = _read_request(db, proof["system_advance"]["advance_journal_id"])
    receipt = _validated_system_advance(db, advance)
    stop = proof["read_at"]
    _require("to_system_time" in advance["params"]["until"]
             and receipt["connection_id"] == m["connection_id"]
             and receipt["poll_journal_id"] == proof["system_advance"]["poll_journal_id"]
             and receipt["boundary"] == stop and stop["system_time"] == end["system_time"]
             and start["position"] <= stop["position"] <= end["position"]
             and start["wall_time"] <= stop["wall_time"] <= stopped["finished_at"] <= end["wall_time"],
             "unsupported_measurement")
    methods = {row["method"] for row in db.execute("""SELECT DISTINCT method FROM evaluation_requests
        WHERE evaluation_run_id=? AND actor_run_id=? AND channel='service'
        AND json_extract(terminal_json,'$.outcome')='ok'""", (run_id, run["procedure_run_id"]))}
    _require(SERVICES <= methods, "unsupported_runtime")

    submission = read_json(db, m["submission_blob"])
    saved_request = submission["request"]
    bindings = {"submission_id": m["submission_id"], "connection_id": m["connection_id"],
                "candidate_run_id": m["candidate_run_id"], "participant": participant,
                "purpose": "final", "instance": instance_ref}
    if (request_digest(submission) != m["submission_digest"] or submission["evaluation_run_id"] != run_id
            or submission["actor_run_id"] != run["procedure_run_id"]
            or any(saved_request.get(key) != value for key, value in bindings.items())):
        raise ValueError("Measurement submission content integrity failure.")
    public = {"evaluation_version": evaluation_version, "run_id": run_id, "revision": revision,
              "measurement_id": measurement_id, "environment_version": environment_ref, "environment": environment,
              "task_instance_version": instance_ref, "task_version": task_ref, "candidate_version": candidate_ref,
              "participant": participant, "initial": initial, "start_system_time": 0,
              "end_system_time": end["system_time"], "function_image_id": functions["imageId"],
              "candidate_image_id": candidate_docker["imageId"] if candidate_docker else None,
              "simcraft_version": sdk["version"]}
    options = {"initial": initial, "events": events, "environment": environment,
               "participant": participant, "task": task_ref, "instance": instance_ref,
               "system_horizon": end["system_time"],
               **({"control": saved_request["control"]} if "control" in saved_request else {})}
    source = {"evaluation_version": evaluation_version, "run_id": run_id, "revision": revision,
              "measurement_id": measurement_id}
    identity = request_digest([_VERSION, public, options, sdk, deployment, open_digest,
                               advance["content_digest"], start, end, m["submission_digest"]])
    options["source"] = {**source, "plan_id": identity}
    _require(len(canonical_json_bytes(options)) <= _OPTIONS_BYTES, "too_large")
    return {"id": identity, **public}, options, sdk, deployment, evaluation["permissions"]


def preview(store, evaluation_version, run_id, *, revision, measurement_id):
    with read_database(store) as db:
        try:
            plan, *_ = _plan(db, evaluation_version, run_id, revision, measurement_id)
        except _Unavailable as problem:
            return {"status": "unavailable", "reason": str(problem)}
    return {"status": "available", "plan": plan}



def _current_docker_command():
    command = shutil.which("docker")
    if command is None and sys.platform == "darwin":
        command = shutil.which("/Applications/Docker.app/Contents/Resources/bin/docker")
    return command

def materialize(store, evaluation_version, run_id, *, revision, measurement_id, expected_plan_id, state_dir):
    from ._simcraft_project import _sdk_identity
    from .candidate_runtime import CandidateDockerBackend

    with read_database(store) as db:
        try:
            plan, options, sdk, deployment, permissions = _plan(db, evaluation_version, run_id, revision, measurement_id)
        except _Unavailable as problem:
            return {"status": "unavailable", "reason": str(problem)}
    if expected_plan_id != plan["id"]:
        raise ValueError("The reviewed measurement rerun plan has changed.")
    try:
        docker = _current_docker_command() if os.name == "posix" and _sdk_identity() == sdk else None
    except (PackageNotFoundError, OSError, ValueError):
        docker = None
    if docker is None:
        return {"status": "unavailable", "reason": "provider_unavailable"}
    # GUI launches may have a narrower PATH than the terminal. Pin the current
    # executable in the recipe sent to review, never an executable from history.
    deployment["functions"]["dockerCommand"] = docker
    if "candidate" in deployment:
        deployment["candidate"]["dockerCommand"] = docker

    runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": {"backends": {}, "participants": {}}}
    if deployment.get("candidate") is not None:
        state = _directory(state_dir, create=True)
        candidate = CandidateDockerBackend(state / "rerun-candidate", resource_store=store,
                                           **candidate_options(deployment["candidate"]))
        runtime["spec"] = {"backends": {"candidate": candidate.binding(store)},
                           "participants": {plan["participant"]: {"candidate": "candidate"}}}
    with tempfile.TemporaryDirectory(prefix="optpilot-measurement-rerun-") as temporary:
        source = Path(temporary)
        shutil.copyfile(Path(__file__).with_name("_measurement_rerun_procedure.py"), source / "procedure.py")
        procedure = freeze_directory(store, source)

    evaluation = {"$schema": DEFINITION_SCHEMA, "kind": "Evaluation", "spec": {
        "instances": [plan["task_instance_version"]], "participants": {plan["participant"]: plan["candidate_version"]},
        "assignments": [{"participant": plan["participant"], "instances": [plan["task_instance_version"]]}],
        "environments": {plan["environment"]: plan["environment_version"]},
        "procedure": {"source": procedure, "command": [Path(sys.executable).name, "procedure.py"], "options_schema": {"const": options}},
        "procedure_options": options, "permissions": permissions, "trials": {}, "budget": {"limits": []}, "report": {},
    }}
    ref = register_definition(store, evaluation, name="Measurement simulation rerun",
                              artifact_id="measurement-rerun:" + plan["id"])["ref"]
    return {"evaluation_ref": ref, "runtime": runtime, "profile": "interaction",
            "environment": plan["environment"], "deployment": deployment}
