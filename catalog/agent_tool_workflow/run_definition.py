"""Register a definition-v1 reporting project and run a reviewed local batch Evaluation."""

import argparse
import json
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory

from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_queries import evaluation_activity_detail, evaluation_activity_page, evaluation_page, evaluation_report
from optpilot.local_evaluation import inspect_local_deployment, launch_local_evaluation
from optpilot.starter import initialize
import yaml

if __package__:
    from .grading import CASES, evaluate
else:
    from grading import CASES, evaluate


SOURCE = Path(__file__).resolve().parent
RUN_ID = "reporting-tool-workflows"
SOURCE_WORKER = ("grading.py", "toolkit.py", "usage.csv")


def record_schema(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


CASE = record_schema(case={"enum": list(CASES)})
WORKFLOW = record_schema(
    workflow={"enum": ["separate", "combined"]},
    priority={"enum": ["arrival", "deadline"]},
    retry_limit={"type": "integer", "minimum": 0, "maximum": 1},
)
OBJECTIVES = {
    "valid_results": "maximize",
    "on_time_results": "maximize",
    "tool_attempts": "minimize",
    "retries": "minimize",
    "terminal_p95_ticks": "minimize",
}
SCORE = record_schema(**{metric: {"type": "integer", "minimum": 0} for metric in OBJECTIVES})


def envelope(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def registrations(project, image, docker):
    root = initialize(project.resolve())
    store = root / ".optpilot" / "experiments"
    files = root / "workflow"
    files.mkdir()
    for filename in SOURCE_WORKER:
        copyfile(SOURCE / filename, files / filename)
    for filename in ("worker.py", "procedure.py", "functions.py"):
        copyfile(SOURCE / "evaluation" / filename, files / filename)
    copyfile(SOURCE / "README.md", root / "README.md")
    program = freeze_batch_adapter_program(store)
    with TemporaryDirectory(prefix="optpilot-reporting-adapter-") as tmp:
        staged = materialize_resource(store, program["source"], Path(tmp) / "adapter")
        staged.chmod(0o755)
        for filename in (*SOURCE_WORKER, "worker.py"):
            copyfile(files / filename, staged / filename)
        program["source"] = freeze_directory(store, staged)
    with TemporaryDirectory(prefix="optpilot-reporting-evaluation-") as tmp:
        staged = Path(tmp)
        for filename in ("procedure.py", "functions.py"):
            copyfile(files / filename, staged / filename)
        source = freeze_directory(store, staged)

    def save(name, kind, spec, title):
        document = envelope(kind, spec)
        stored = register_definition(store, document, artifact_id="reporting-workflow:" + name, name=title)
        write_json(root / "definitions" / f"{name}.json", document)
        return stored["ref"]

    def function(name):
        return {"source": source, "command": ["python", "functions.py", name]}

    interface = save("interface", "EnvironmentInterface", {
        "operations": {"evaluate_workload": {"call_mode": "proactive", "arguments_schema": record_schema(workload=CASE, workflow=WORKFLOW),
            "result_schema": record_schema(metrics=SCORE, evidence={"type": "object"})}},
        "events": {},
    }, "Reporting workload interface")
    backend = DockerExecutionBackend(root / ".optpilot" / "simulation", resource_store=store,
                                     image_id=image, docker_command=docker, timeout_seconds=30, max_output_bytes=65536)
    environment = save("environment", "Environment", {
        "environment_interface": interface, "implementation": program, "mode": "create",
        "config": {"backend": "simulation", "worker_command": ["python", "worker.py"], "resource_pointers": []},
        "backends": {"simulation": backend.binding(store)},
    }, "SQLite tools and capacity model")
    projection = {"sources": {"parameters": {"kind": "parameters"}}, "project": function("context"), "schema": CASE}
    task = save("task", "Task", {
        "environment_interface": interface, "parameters": CASE, "context": projection,
        "decisions": {"workflow_settings": {"operations": ["evaluate_workload"], "arguments_scope": function("scope"),
            "value_schema": WORKFLOW, "map": function("map"), "call_mode": "proactive", "observe": projection}},
        "score": {"sources": {"calls": {"kind": "calls", "name": "evaluate_workload", "take": "history",
            "window": "measurement", "origin": "measurement"}}, "compute": function("score"), "schema": SCORE,
            "interpretation": {"objectives": {"/" + name: direction for name, direction in OBJECTIVES.items()},
            "constraints": []}},
    }, "Produce verifiable usage results under tool capacity limits")
    manifest = yaml.safe_load((SOURCE / "optpilot.experiment.yaml").read_bytes())
    cases = {
        row["private"]["case"]: save(row["id"], "TaskInstance", {
            "task": task, "parameters": row["private"],
            "background": {"prepare": [], "checks": [], "programs": {}},
        }, row["name"]) for row in manifest["instances"]
    }
    participants = {
        row["id"]: save(row["id"], "Candidate", {"implementations": [{"task": task, "bindings": {
            "workflow": {"kind": "value", "decision": "workflow_settings", "value": row["value"],
                         "invoke": {"when": "on_start", "operation": "evaluate_workload"}},
        }}]}, row["name"]) for row in manifest["candidates"]
    }
    options = {"task": task, "cases": cases}
    evaluation = save("evaluation", "Evaluation", {
        "instances": list(cases.values()), "participants": participants,
        "assignments": [{"participant": name, "instances": list(cases.values())} for name in participants],
        "environments": {"reporting": environment},
        "procedure": {"source": source, "command": [sys.executable, "procedure.py"],
                      "options_schema": record_schema(task={"const": task}, cases={"const": cases})},
        "procedure_options": options, "permissions": function("permissions"),
        "trials": {}, "budget": {"limits": []}, "report": {},
    }, "Compare reporting workflows across fixed workloads")
    selected = {"interface": interface, "environment": environment, "task": task, "instances": cases,
                "candidates": participants, "evaluation": evaluation}
    write_json(root / "versions.json", selected)
    runtime = envelope("RuntimeSettings", {"backends": {}, "participants": {}})
    write_json(root / "runtime.json", runtime)
    args = {"state_dir": root / ".optpilot" / "controller", "evaluation_ref": evaluation, "runtime": runtime,
            "profile": "batch", "environment": "reporting", "deployment": {
                "initializationSchema": {"type": "null"},
                "functions": {"imageId": image, "dockerCommand": backend.executable,
                              "timeoutSeconds": 30, "maxOutputBytes": 65536},
            }}
    return root, store, selected, args


def verify(store, selected, candidates, revision):
    evaluation = selected["evaluation"]

    def activity(kind):
        observed = evaluation_activity_page(store, evaluation, RUN_ID, kind=kind, limit=100)
        if observed["status"] != "available" or observed["page"]["has_more"]:
            raise RuntimeError(f"Cannot verify complete {kind} records.")
        return observed["page"]["items"]

    report = evaluation_report(store, evaluation, RUN_ID, revision=revision)["report"]
    measurements = activity("measurement")
    keys = {(participant, instance) for participant in candidates for instance in selected["instances"].values()}
    if len(measurements) != len(keys) or any(row["status"] != "completed" for row in measurements):
        raise RuntimeError("The Evaluation did not complete every declared measurement.")
    by_key = {(row["participant"], row["task_instance_version"]): row for row in measurements}
    if by_key.keys() != keys or any(row["candidate_version"] != selected["candidates"][row["participant"]]
                                   for row in measurements):
        raise RuntimeError("The measurement versions do not match the authored Evaluation.")
    calls = activity("call")
    call_by_measurement = {row["measurement_id"]: row for row in calls}
    scores = {
        row["scores"][0]["measurement_ids"][0]: row["scores"][0]["value"]
        for row in report["rows"] if row["status"] == "complete" and len(row["scores"]) == 1
        and row["scores"][0]["status"] == "complete" and len(row["scores"][0]["measurement_ids"]) == 1
    }
    if (len(calls) != len(keys) or len(report["rows"]) != len(keys) or
            call_by_measurement.keys() != scores.keys() or scores.keys() != {row["id"] for row in measurements}):
        raise RuntimeError("Expected one successful workload call and sealed score for every measurement.")
    reference_cases = {ref: case for case, ref in selected["instances"].items()}
    audit = []
    for (participant, instance), measurement in sorted(by_key.items()):
        case = reference_cases[instance]
        call = call_by_measurement[measurement["id"]]
        detail = evaluation_activity_detail(store, evaluation, RUN_ID, kind="call", identity=call["id"])
        state = json.loads(detail["detail_json"])["state"]
        if state["status"] != "succeeded" or state["uncertainty"] or call["operation"] != "evaluate_workload":
            raise RuntimeError("The recorded workload call did not complete.")
        result = state["result"]
        expected = evaluate(candidates[participant], {"private": {"case": case}})
        if result != expected or scores[measurement["id"]] != expected["metrics"]:
            raise RuntimeError("Sealed score or call evidence disagrees with the native benchmark.")
        audit.append({"case": case, "participant": participant, "measurement": measurement["id"], "call": call["id"],
                      "metrics": result["metrics"], "evidence": result["evidence"]})
    return {"status": "verified", "report": report, "measurements": audit}


def verify_project(root):
    store = root / ".optpilot" / "experiments"
    selected = json.loads((root / "versions.json").read_bytes())
    candidate_values = {
        name: read_definition(store, ref)["document"]["spec"]["implementations"][0]["bindings"]["workflow"]["value"]
        for name, ref in selected["candidates"].items()
    }
    runs = evaluation_page(store, evaluation_version=selected["evaluation"])["evaluations"]
    run, = [row for row in runs if row["id"] == RUN_ID]
    if run["sealed_at"] is None:
        raise ValueError("The saved Evaluation has not sealed.")
    summary = verify(store, selected, candidate_values, run["report_revision"])
    write_json(root / "evaluation-report.json", summary)
    print(json.dumps({"verified": len(summary["measurements"]), "report": str(root / "evaluation-report.json")}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--image", help="Immutable ID of an existing Linux Python Docker image")
    parser.add_argument("--docker", default="docker", help="Docker executable")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="Approve execution of the checked-in local Adapter and Procedure")
    mode.add_argument("--register-only", action="store_true", help="Create an inspectable project without contacting Docker")
    mode.add_argument("--verify-only", action="store_true", help="Verify a saved run without Docker using the same catalog source")
    args = parser.parse_args()
    project = args.project.expanduser().resolve()
    if args.verify_only:
        if args.image:
            parser.error("--verify-only cannot be combined with --image")
        verify_project(project)
        return
    if args.image is None:
        parser.error("--image is required when registering a new project")
    root, store, selected, deployment = registrations(project, args.image, args.docker)
    if args.register_only:
        print(json.dumps({"registered": True, "project": str(root), "evaluation": selected["evaluation"]}, indent=2))
        return
    review = inspect_local_deployment(store, **deployment)
    write_json(root / "deployment-review.json", review)
    if not review["ready"]:
        raise SystemExit(f"Deployment is unavailable. Inspect {root / 'deployment-review.json'}.")
    if not args.execute:
        print(json.dumps({"ready": True, "project": str(root), "evaluation": selected["evaluation"]}, indent=2))
        return
    result = launch_local_evaluation(store, **deployment, run_id=RUN_ID, expected_deployment_id=review["deployment_id"])
    run = result["evaluation"]
    if run["sealed_at"] is None or result["procedure"] != {"status": "succeeded", "uncertainty": False}:
        raise SystemExit(f"Evaluation did not seal successfully. Inspect the ledger in {root}.")
    verify_project(root)


if __name__ == "__main__":
    main()
