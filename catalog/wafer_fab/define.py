"""Rebuild the maintenance study in a new Core store. Use a trusted Wafer Fab project only."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from optpilot import simcraft
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def read(path):
    return json.loads(path.read_bytes())


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


def identity(key, name):
    """The artifact ID and display name both contribute to the version ID."""
    return {"artifact_id": "wafer-fab-capacity-" + key, "name": name}


def program(source, script, options):
    """Pin the exact options accepted by this controller or procedure."""
    return {
        "source": source, "command": ["python3", script],
        "options_schema": {
            "type": "object", "additionalProperties": False,
            "properties": {k: {"const": v} for k, v in options.items()},
            "required": list(options),
        },
    }


def decision(name, operation, functions):
    """Observe the request and let the project's scope function check the chosen ID."""
    def function(entry):
        return {"source": functions, "command": ["python3", "functions.py", entry]}

    return {
        "operations": [name], "call_mode": "on_request", "information_group": "controller",
        "arguments_scope": function("scope"), "value_schema": operation["arguments_schema"],
        "observe": {
            "delivery": "on_request", "sources": {"request": {"kind": "request"}},
            "project": function("observe"), "schema": operation["request_data_schema"],
        },
    }


def register_fab(store, provider_source, directory):
    provider = materialize_resource(store, provider_source, directory)
    name = read(provider / "project" / "workbench.json")["name"]

    # EnvironmentInterface
    with simcraft.load_project(provider / "project") as model:
        contract = simcraft.describe(model)["interface"]
    operations = contract["spec"]["operations"]
    events = contract["spec"]["events"]
    expected = {"dispatch", "assign_oht", "select_stocker", "pair_furnace"}
    if set(operations) != expected or set(events) != {"finished"}:
        raise ValueError("Unexpected Wafer Fab interface.")
    interface = register_definition(
        store, contract, artifact_id=name + ":interface"
    )["ref"]
    # End EnvironmentInterface

    # Environment
    fab = document("Environment", {
        "environment_interface": interface,
        "mode": "create", "config": {}, "backends": {},
        "implementation": {
            "source": provider_source,
            "command": ["python", "provider.py"],
            "options_schema": {"type": "null"},
        },
    })
    environment = register_definition(
        store, fab, artifact_id=name + ":environment", name=name
    )["ref"]
    # End Environment
    return interface, environment, operations


def define(project, store):
    project = Path(project).resolve(strict=True)
    index = read(project / "study-index.json")
    study, = (s for s in index["groups"] if s["key"] == "capacity")
    sources = read(project / "optpilot.sources.json")["versions"]

    def snapshot(version, folder):
        files = sources[version]
        path, = (p for p in files.values() if Path(p).parent == Path("sources", folder))
        source = freeze_directory(store, project / path)
        if files.get(source["ref"]) != path:
            raise ValueError(f"Project files differ from the saved version in {path}")
        return source

    # Import the model from a private copy, keeping the supplied project unchanged.
    provider_source = snapshot(index["environment"], "environments")
    with TemporaryDirectory() as temp:
        interface, environment, operations = register_fab(
            store, provider_source, Path(temp) / "provider"
        )

    refs = study["refs"]
    functions = snapshot(refs["task"], "tasks")
    task_name = study["name"]
    task_info = identity("task", task_name)
    instance_info = identity("instance", task_name + " · 48 h")
    template = read(project / "definitions" / "wafer-fab-capacity-task.json")["spec"]

    # Task
    controlled = ["assign_oht", "select_stocker"]
    # Score the final "finished" event. The fab counts output at hour 12.
    goals = {
        "objectives": {"/shift_completed": "maximize", "/last_s": "minimize"},
        "constraints": [
            "/completed_residual", "/hot_completed_residual",
            "/processed_residual",
        ],
    }
    dispatch = document("Task", {
        **template, "environment_interface": interface,
        "decisions": {
            op: decision(op, operations[op], functions) for op in controlled
        },
        "score": {**template["score"], "interpretation": goals},
    })
    task = register_definition(store, dispatch, **task_info)["ref"]
    # End Task

    metrics = template["parameters"]["properties"]["metrics"]["const"]
    background = {"prepare": [], "programs": {}, "checks": []}

    # TaskInstance
    # The default strategy handles tool assignment and furnace batching.
    initial = {"fleet": 20, "strategy": "nearest", "controlled": controlled}
    maintenance = document("TaskInstance", {
        "task": task, "background": background,
        "parameters": {
            "initial": initial, "horizon_seconds": 48 * 3600,
            "operations": controlled, "metrics": metrics,
            "limits": {
                "completed": ["min", 360], "hot_completed": ["min", 23],
                "processed": ["min", 7482],
            },
        },
    })
    instance = register_definition(store, maintenance, **instance_info)["ref"]
    # End TaskInstance

    # The Desktop project tags its earliest-arrival policy as the control.
    idle, arrival = study["variants"]
    controllers = {
        "oldest": snapshot(refs["candidate"], "candidates"),
        "nearest": snapshot(refs["control_candidate"], "candidates"),
    }
    evaluation_info = {
        "oldest": identity("evaluation", idle + " · " + task_name),
        "nearest": identity("control_evaluation", arrival + " · " + task_name),
    }

    # Candidate
    # "nearest" ranks vehicles by pickup time. Both use the closest stocker.
    policies = {
        "oldest": identity("candidate", idle),
        "nearest": identity("control_candidate", arrival),
    }
    candidates = {}
    for policy, info in policies.items():
        options = {"policy": policy, "operations": controlled}
        binding = {
            "kind": "program", "decisions": controlled, "options": options,
            "program": program(controllers[policy], "controller.py", options),
        }
        rule = document("Candidate", {"implementations": [
            {"task": task, "bindings": {"controller": binding}},
        ]})
        candidates[policy] = register_definition(store, rule, **info)["ref"]
    # End Candidate

    procedure_source = snapshot(refs["evaluation"], "evaluations")
    procedure_options = {"evidence_poll_seconds": 1, "evidence_wait_seconds": 60}
    settings = {
        "procedure_options": procedure_options,
        "permissions": {"source": functions, "command": ["python3", "permissions.py"]},
        "budget": {"limits": []}, "trials": {}, "report": {},
    }

    # Evaluation
    procedure = program(procedure_source, "procedure.py", procedure_options)
    evaluations = {}
    for policy, candidate in candidates.items():
        plan = document("Evaluation", {
            "environments": {"simulation": environment},
            "instances": [instance],
            "participants": {"controller": candidate},
            "assignments": [
                {"participant": "controller", "instances": [instance]},
            ],
            "procedure": procedure, **settings,
        })
        info = evaluation_info[policy]
        evaluations[policy] = register_definition(store, plan, **info)["ref"]
    # End Evaluation

    actual = {
        "interface": interface, "environment": environment,
        "task": task, "instance": instance,
        "candidate": candidates["oldest"], "evaluation": evaluations["oldest"],
        "control_candidate": candidates["nearest"], "control_evaluation": evaluations["nearest"],
    }
    expected = {"interface": index["interface"], "environment": index["environment"], **refs}
    if actual != expected:
        keys = actual.keys() | expected.keys()
        changed = sorted(k for k in keys if actual.get(k) != expected.get(k))
        raise ValueError(f"Wafer Fab versions differ from the study index for {', '.join(changed)}.")
    return actual


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="Trusted Wafer Fab project directory")
    parser.add_argument("store", type=Path, help="New Core store directory")
    args = parser.parse_args()
    args.store.mkdir()
    print(json.dumps(define(args.project, args.store), indent=2))
