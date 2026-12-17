"""Scaffold and run the fixed SimCraft queue Evaluations."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

from optpilot._batch_runner import BatchEvaluationRunner
from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.callback_adapter_runtime import resolve_callback_host
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


TEMPLATE = Path(__file__).resolve().parent
INITIAL = {"arrivals": 6, "ticks": 4}
FILES = {"simulation": ("model.py", "worker.py", "workbench.json", "playback.html"),
         "evaluation": ("functions.py", "procedure.py")}
INTERACTIVE_FILES = ("functions.py", "procedure.py", "controller.py")
INTERACTIVE_RUN = "simcraft-queue-interaction"
CAPACITIES = [1, 2, 1, 2]


def record_schema(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


INITIAL_SCHEMA = record_schema({name: {"type": "integer", "minimum": 1, "maximum": 100} for name in INITIAL})
ARGUMENTS_SCHEMA = record_schema({"capacity": {"type": "integer", "enum": [1, 2]}})
COUNT_SCHEMA = {"type": "integer", "minimum": 0}


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def copy_interactive_programs(destination):
    destination.mkdir()
    for filename in INTERACTIVE_FILES:
        shutil.copyfile(TEMPLATE / "interactive" / filename, destination / filename)


def scaffold(root, *, interactive=False):
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Scaffolding needs an empty directory.")
    for name, files in FILES.items():
        (root / name).mkdir()
        for filename in files:
            shutil.copyfile(TEMPLATE / name / filename, root / name / filename)
    if interactive:
        shutil.copyfile(TEMPLATE / "simulation" / "interactive.py", root / "simulation" / "interactive.py")
        copy_interactive_programs(root / "interactive")
    (root / "dependencies").mkdir()
    shutil.copyfile(TEMPLATE / "provenance.json", root / "dependencies" / "simcraft-reference.json")


def freeze_programs(root, store):
    program = freeze_batch_adapter_program(store)
    with tempfile.TemporaryDirectory(prefix="optpilot-queue-source-") as temporary:
        adapter = materialize_resource(store, program["source"], Path(temporary) / "adapter")
        adapter.chmod(0o755)
        for name in FILES["simulation"]:
            shutil.copyfile(root / "simulation" / name, adapter / name)
        program["source"] = freeze_directory(store, adapter)
    with tempfile.TemporaryDirectory(prefix="optpilot-queue-evaluation-") as temporary:
        source = Path(temporary)
        for name in FILES["evaluation"]:
            shutil.copyfile(root / "evaluation" / name, source / name)
        evaluation = freeze_directory(store, source)
    return program, evaluation


def register_interactive(root, *, store=None):
    import runpy

    source = root / "simulation"
    if not (source / "interactive.py").is_file():
        raise ValueError("Generate the project with scaffold --interactive.")
    contracts = TEMPLATE / "simulation"
    # Read the reference declarations without running the generated project.
    sys.path.insert(0, str(contracts))
    try:
        bridge = runpy.run_path(str(contracts / "interactive.py"))
        sdk = bridge["installed_sdk"]()
    finally:
        sys.path.pop(0)
    store = root / "ledger" if store is None else store
    with tempfile.TemporaryDirectory(prefix="optpilot-simcraft-interactive-") as directory:
        staged = Path(directory)
        for filename in ("model.py", "worker.py", "interactive.py"):
            shutil.copyfile(source / filename, staged / filename)
        program = {"source": freeze_directory(store, staged), "command": ["python", "interactive.py"],
                   "options_schema": {"type": "null"}}
    interface = register_definition(store, document("EnvironmentInterface", bridge["INTERFACE"]),
                                    artifact_id="simcraft-interactive:interface")["ref"]
    environment = register_definition(store, document("Environment", {
        "environment_interface": interface, "implementation": program, "mode": "create", "config": {}, "backends": {},
    }), artifact_id="simcraft-interactive:environment")["ref"]
    resolution = resolve_callback_host(store, environment, deployment={"standalone_simcraft": sdk["sdk_sha256"]},
                                       initialization_schema=bridge["INITIAL_SCHEMA"])
    return {"environment": environment, "interface": interface, "resolution": resolution}


def setup_interactive(root, image_id, docker_command):
    from optpilot.candidate_runtime import CandidateDockerBackend
    from optpilot.definition_store import read_definition

    registration = register_interactive(root)
    store = root / "ledger"
    definitions = root / "interactive-definitions"
    definitions.mkdir(exist_ok=True)
    authored = root / "interactive"
    if not authored.exists():
        copy_interactive_programs(authored)  # Upgrade a scaffold that included only the Callback Adapter.
    with tempfile.TemporaryDirectory(prefix="optpilot-queue-programs-") as temporary:
        source = Path(temporary)
        for filename in INTERACTIVE_FILES:
            shutil.copyfile(authored / filename, source / filename)
        programs = freeze_directory(store, source)

    def save(name, kind, spec):
        value = document(kind, spec)
        ref = register_definition(store, value, artifact_id="simcraft-interactive:" + name)["ref"]
        write_json(definitions / f"{name}.json", value)
        registration[name] = ref
        return ref

    def function(name):
        return {"source": programs, "command": ["python3", "functions.py", name]}

    for name in ("interface", "environment"):
        write_json(definitions / f"{name}.json", read_definition(store, registration[name])["document"])
    initialization = registration["resolution"]["initialization_schema"]
    interface = read_definition(store, registration["interface"])["document"]["spec"]
    operation = interface["operations"]["choose_capacity"]
    observation = operation["request_data_schema"]
    parameters = {"kind": "parameters"}
    task = save("task", "Task", {
        "environment_interface": registration["interface"], "parameters": initialization,
        "context": {"sources": {"parameters": parameters}, "project": function("context"), "schema": initialization},
        "decisions": {"capacity": {"operations": ["choose_capacity"], "arguments_scope": function("scope"),
            "value_schema": operation["arguments_schema"], "call_mode": "on_request",
            "observe": {"sources": {"request": {"kind": "request"}}, "project": function("observe"),
                        "schema": observation, "delivery": "on_request"}}},
        "stop": {"sources": {"seconds": {**parameters, "pointer": "/ticks"}},
                 "compute": {"kind": "elapsed_system_time_at_least", "version": 1},
                 "schedule": {"every": {"clock": "system", "seconds": 1}}},
        "score": {"sources": {"parameters": parameters, "latest": {"kind": "events", "name": "queue_tick",
                    "take": "latest", "window": "measurement", "missing": "error"}},
                  "compute": function("score"), "schema": observation,
                  "interpretation": {"objectives": {"/completed": "maximize", "/waiting": "minimize"}, "constraints": []}},
    })
    instance = save("instance", "TaskInstance", {"task": task, "parameters": INITIAL,
                    "background": {"prepare": [], "programs": {}, "checks": []}})
    candidate = save("candidate", "Candidate", {"implementations": [{"task": task, "bindings": {"controller": {
        "kind": "program", "decisions": ["capacity"], "program": {"source": programs,
            "command": ["python3", "controller.py"], "options_schema": record_schema({"capacities": {"const": CAPACITIES}})},
        "options": {"capacities": CAPACITIES}}}}]})
    options = {"initial": INITIAL, "task": task, "instance": instance}
    save("evaluation", "Evaluation", {
        "instances": [instance], "participants": {"controller": candidate},
        "assignments": [{"participant": "controller", "instances": [instance]}],
        "environments": {"queue": registration["environment"]},
        "procedure": {"source": programs, "command": [sys.executable, "procedure.py"],
                      "options_schema": record_schema({key: {"const": value} for key, value in options.items()})},
        "procedure_options": options, "permissions": function("permissions"),
        "trials": {}, "budget": {"limits": []}, "report": {},
    })
    backend = CandidateDockerBackend(root / "interactive-candidate", resource_store=store,
                                     image_id=image_id, docker_command=docker_command, timeout_seconds=600)
    runtime = document("RuntimeSettings", {"backends": {"candidate": backend.binding(store)},
                       "participants": {"controller": {"candidate": "candidate"}}})
    write_json(definitions / "runtime.json", runtime)
    write_json(root / "interactive-registration.json", registration)
    deployment = {"initializationSchema": initialization,
        "functions": {"imageId": image_id, "dockerCommand": backend.executable,
                      "timeoutSeconds": 30, "maxOutputBytes": 65536, "nativeEngineReads": True},
        "candidate": {"imageId": image_id, "dockerCommand": backend.executable,
                      "timeoutSeconds": 600, "maxLineBytes": 1048576, "maxStderrBytes": 65536,
                      "maxMessages": 100000, "maxJournalBytes": 67108864},
    }
    return {"state_dir": root / "interactive-controller", "evaluation_ref": registration["evaluation"],
            "runtime": runtime, "profile": "interaction", "environment": "queue", "deployment": deployment}


def verify_interactive(root):
    from optpilot._evaluation_store import read_json
    from optpilot._experiment_store import read_database
    from optpilot.evaluation_queries import evaluation_report
    from optpilot.local_evaluation import local_evaluation_status

    def expect(condition, message):
        if not condition:
            raise RuntimeError(f"Interactive queue verification failed. {message}")

    store = root / "ledger"
    status = local_evaluation_status(state_dir=root / "interactive-controller", run_id=INTERACTIVE_RUN)
    run = status["evaluation"]
    expect(run is not None and run["sealed_at"] is not None and not status["controller"]["active"]
           and status["procedure"] == {"status": "succeeded", "uncertainty": False}, "The Evaluation has not sealed successfully.")
    report = evaluation_report(store, status["evaluation_version"], INTERACTIVE_RUN, revision=run["report_revision"])["report"]
    with read_database(store) as db:
        measurements = db.execute("""SELECT m.*, c.system_id, c.termination_confirmed_at, p.closed_at AS candidate_closed_at
            FROM evaluation_measurements AS m JOIN evaluation_connections AS c ON c.connection_id=m.connection_id
            JOIN evaluation_candidate_runs AS p ON p.id=m.candidate_run_id WHERE m.evaluation_run_id=?""", (INTERACTIVE_RUN,)).fetchall()
        expect(len(measurements) == 1, "Expected one measurement.")
        measurement = measurements[0]
        start, end = [json.loads(measurement[name] or "null") for name in ("start_json", "end_json")]
        expect(measurement["status"] == "completed" and measurement["closing_reason"] == "task_stop" and start and end
               and [start["system_time"], end["system_time"]] == [0, 4], "Task Stop did not close the interval [0, 4].")
        expect(measurement["termination_confirmed_at"] is not None and measurement["candidate_closed_at"] is not None,
               "The Candidate and create-mode system did not close.")
        calls = [(row["request_id"], row["operation"], json.loads(row["state_json"])) for row in db.execute(
            "SELECT request_id,operation,state_json FROM evaluation_calls WHERE measurement_id=? ORDER BY rowid",
            (measurement["measurement_id"],))]
        messages = [read_json(db, row[0]) for row in db.execute("""SELECT envelope_blob FROM evaluation_message_records
            WHERE system_id=? AND payload_type IN ('event','operation_requested','request_closed') ORDER BY position""",
            (measurement["system_id"],))]
    request_ids = [f"queue-capacity-{number}" for number in range(1, 5)]
    requests = [item for item in messages if item["payload"]["type"] == "operation_requested"]
    answers = [item["payload"] for item in messages if item["payload"]["type"] == "request_closed"]
    expect([(item["payload"]["request_id"], item["system_time"]) for item in requests] == list(zip(request_ids, [None, 1, 2, 3]))
           and [(item["request_id"], item["reason"]) for item in answers] == list(zip(request_ids, ["answered"] * 4)),
           "Expected all four original requests and their answers, including the request from Open.")
    capacities = [state.get("result") for _, _, state in calls]
    expect([(request_id, operation) for request_id, operation, _ in calls] == list(zip(request_ids, ["choose_capacity"] * 4))
           and all(state["status"] == "succeeded" and state["uncertainty"] is False for _, _, state in calls)
           and capacities == [1, 2, 1, 2], "The Candidate did not submit the four expected capacities.")
    events = [item for item in messages if item["payload"]["type"] == "event"]
    # Six arrivals at tick one, subtract each accepted capacity, then accumulate the backlog over four ticks.
    expected = [{"completed": 1, "backlog": 5, "waiting": 5}, {"completed": 3, "backlog": 3, "waiting": 8},
                {"completed": 4, "backlog": 2, "waiting": 10}, {"completed": 6, "backlog": 0, "waiting": 10}]
    expect([(item["system_time"], item["payload"]["event"], item["payload"]["data"]) for item in events]
           == list(zip(range(1, 5), ["queue_tick"] * 4, expected)), "The original tick events differ from the expected queue trace.")
    rows = report["rows"]
    expect(len(rows) == 1 and rows[0]["status"] == "complete" and len(rows[0]["scores"]) == 1, "Expected one complete report score.")
    score = rows[0]["scores"][0]
    expect(score["status"] == "complete" and score["measurement_ids"] == [measurement["measurement_id"]]
           and score["value"] == expected[-1], "The sealed score differs from the expected result.")
    return {"status": "passed", "evaluation": status["evaluation_version"], "run_id": INTERACTIVE_RUN,
            "capacities": capacities, "events": events, "report": report}


def run_interactive(root, image_id, docker_command, *, review_only=False):
    from optpilot.local_evaluation import inspect_local_deployment, launch_local_evaluation

    args = setup_interactive(root, image_id, docker_command)
    store = root / "ledger"
    review = inspect_local_deployment(store, **args)
    write_json(root / "interactive-deployment.json", review)
    if review_only:
        return review
    if not review["ready"]:
        raise RuntimeError(f"Inspect the deployment issues in {root / 'interactive-deployment.json'}.")
    launch_local_evaluation(store, **args, run_id=INTERACTIVE_RUN, expected_deployment_id=review["deployment_id"])
    result = verify_interactive(root)
    write_json(root / "interactive-report.json", result)
    return result


def setup(root, store, backend):
    program, evaluation_source = freeze_programs(root, store)
    definitions = root / "definitions"
    definitions.mkdir(exist_ok=True)

    def save(name, kind, spec):
        value = document(kind, spec)
        ref = register_definition(store, value, artifact_id="simcraft-queue:" + name)["ref"]
        (definitions / f"{name}.json").write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        return ref

    interface = save("interface", "EnvironmentInterface", {
        "operations": {"evaluate": {"call_mode": "proactive", "arguments_schema": ARGUMENTS_SCHEMA,
                                    "result_schema": record_schema({key: COUNT_SCHEMA for key in ("completed", "backlog", "waiting")})}},
        "events": {},
    })
    environment = save("environment", "Environment", {
        "environment_interface": interface, "implementation": program, "mode": "create",
        "config": {"backend": "simulation", "worker_command": ["python", "worker.py"], "resource_pointers": []},
        "backends": {"simulation": backend.binding(store)},
    })
    functions = {name: {"source": evaluation_source, "command": ["python", "functions.py", name]}
                 for name in ("context", "arguments_scope", "permissions", "completed", "waiting")}
    projection = {"sources": {}, "project": functions["context"], "schema": {"type": "null"}}
    procedure = {"source": evaluation_source, "command": [sys.executable, "procedure.py"],
                 "options_schema": record_schema({"initial": INITIAL_SCHEMA, "task": {"type": "string"}, "instance": {"type": "string"}})}
    evaluations = {}
    for metric, direction in (("completed", "maximize"), ("waiting", "minimize")):
        task = save(metric + "-task", "Task", {
            "environment_interface": interface, "parameters": INITIAL_SCHEMA,
            "decisions": {"service_capacity": {"operations": ["evaluate"], "arguments_scope": functions["arguments_scope"],
                                              "value_schema": ARGUMENTS_SCHEMA, "call_mode": "proactive", "observe": projection}},
            "context": projection,
            "score": {"sources": {"calls": {"kind": "calls", "name": "evaluate", "take": "history",
                                           "window": "measurement", "origin": "measurement"}},
                      "compute": functions[metric], "schema": record_schema({metric: COUNT_SCHEMA}),
                      "interpretation": {"objectives": {f"/{metric}": direction}, "constraints": []}},
        })
        instance = save(metric + "-instance", "TaskInstance", {"task": task, "parameters": INITIAL,
                        "background": {"prepare": [], "checks": [], "programs": {}}})
        participants = {}
        for name, capacity in (("one_server", 1), ("two_servers", 2)):
            participants[name] = save(metric + "-" + name, "Candidate", {"implementations": [{"task": task, "bindings": {
                "fixed": {"kind": "value", "decision": "service_capacity", "value": {"capacity": capacity},
                          "invoke": {"when": "on_start", "operation": "evaluate"}},
            }}]})
        evaluations[metric] = save(metric + "-evaluation", "Evaluation", {
            "instances": [instance], "participants": participants,
            "assignments": [{"participant": name, "instances": [instance]} for name in participants],
            "procedure": procedure, "procedure_options": {"initial": INITIAL, "task": task, "instance": instance},
            "environments": {"queue": environment}, "permissions": functions["permissions"],
            "trials": {}, "budget": {"limits": []}, "report": {},
        })
    return environment, evaluations


def run(root, image_id):
    store = root / "ledger"
    backend = DockerExecutionBackend(root / "docker", resource_store=store, image_id=image_id)
    procedure = LocalProcedureBackend(root / "procedure", resource_store=store)
    environment, evaluations = setup(root, store, backend)
    runtime = document("RuntimeSettings", {"backends": {}, "participants": {}})
    reports = {}
    for metric, evaluation in evaluations.items():
        runner = BatchEvaluationRunner(store, evaluation, runtime, state_dir=root / ("controller-" + metric),
            simulation_backend=backend, procedure_backend=procedure, function_backend=backend,
            initialization_schema=INITIAL_SCHEMA, run_id="queue-" + metric)
        try:
            deadline = time.monotonic() + 420
            while time.monotonic() < deadline:
                state = runner.step()
                if state["run"]["sealed_at"] is not None:
                    break
                time.sleep(0.03)
            else:
                raise RuntimeError(f"Evaluation {metric} did not seal. Check {store} for saved evidence.")
            report = state["report"]
            if len(report["rows"]) != 2 or any(row["status"] != "complete" for row in report["rows"]):
                raise RuntimeError(f"Evaluation {metric} has incomplete rows: {report['rows']!r}")
            reports[metric] = report
        finally:
            runner.close()
    result = {"environment": environment, "evaluations": evaluations, "docker_image": image_id, "reports": reports}
    (root / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("scaffold")
    generate.add_argument("directory", type=Path)
    generate.add_argument("--interactive", action="store_true", help="Include the optional Callback adapter model")
    execute = commands.add_parser("run")
    execute.add_argument("directory", type=Path)
    execute.add_argument("--image", required=True, help="Immutable local Docker image ID containing the pinned SimCraft SDK")
    commands.add_parser("register-interactive").add_argument("directory", type=Path)
    interactive = commands.add_parser("run-interactive", help="Run the fixed Candidate through the interactive Evaluation")
    interactive.add_argument("directory", type=Path)
    interactive.add_argument("--image", required=True, help="Immutable local Linux Docker image ID with python3")
    interactive.add_argument("--docker", default="docker", help="Docker executable")
    interactive.add_argument("--review-only", action="store_true", help="Register and inspect the deployment without launching")
    commands.add_parser("verify-interactive", help="Check the sealed interactive result from the local ledger").add_argument("directory", type=Path)
    commands.add_parser("verify-shared", help="Check two connections to one SimCraft Callback host").add_argument("directory", type=Path)
    args = parser.parse_args()
    root = args.directory.expanduser().absolute()
    if args.command == "scaffold":
        scaffold(root, interactive=args.interactive)
    elif args.command == "register-interactive":
        print(json.dumps(register_interactive(root), indent=2, allow_nan=False))
    elif args.command == "run-interactive":
        print(json.dumps(run_interactive(root, args.image, args.docker, review_only=args.review_only), indent=2, allow_nan=False))
    elif args.command == "verify-interactive":
        print(json.dumps(verify_interactive(root), indent=2, allow_nan=False))
    elif args.command == "verify-shared":
        if __package__:
            from .shared import verify_shared
        else:
            from shared import verify_shared

        print(json.dumps(verify_shared(root, register_interactive, INITIAL), indent=2, allow_nan=False))
    else:
        print(json.dumps(run(root, args.image), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
