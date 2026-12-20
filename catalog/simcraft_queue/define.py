"""Author a queue experiment with OptPilot Core. No simulation or Docker needed."""

import argparse
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def record(**fields):
    """A closed JSON object with all the given fields required."""
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def snapshot(store, directory, *files):
    """Freeze only the files this program needs, excluding caches and logs."""
    with TemporaryDirectory() as temporary:
        for filename in files:
            shutil.copyfile(directory / filename, Path(temporary) / filename)
        return freeze_directory(store, temporary)


def register_system(store, root):
    # EnvironmentInterface
    count = {"type": "integer", "minimum": 0}
    state = record(completed=count, backlog=count, waiting=count)
    capacity = {"type": "integer", "enum": [1, 2]}

    interface = register_definition(store, {
        "$schema": DEFINITION_SCHEMA,
        "kind": "EnvironmentInterface",
        "spec": {
            "operations": {"choose_capacity": {
                "call_mode": "on_request",
                "request_data_schema": state,
                "arguments_schema": capacity,
                "result_schema": capacity,
            }},
            "events": {"queue_tick": {"schema": state}},
        },
    }, artifact_id="simcraft-interactive:interface")["ref"]

    # Environment
    simulation = snapshot(store, root / "simulation",
                          "model.py", "worker.py", "interactive.py")
    environment = register_definition(store, {
        "$schema": DEFINITION_SCHEMA,
        "kind": "Environment",
        "spec": {
            "environment_interface": interface,
            "mode": "create",
            "implementation": {
                "source": simulation,
                "command": ["python", "interactive.py"],
                "options_schema": {"type": "null"},
            },
            "config": {}, "backends": {},
        },
    }, artifact_id="simcraft-interactive:environment")["ref"]

    return interface, environment


def register_plans(store, root, interface, environment, plans):
    contract = read_definition(store, interface)["document"]["spec"]
    operation = contract["operations"]["choose_capacity"]
    state = operation["request_data_schema"]
    programs = snapshot(store, root / "interactive",
                        "functions.py", "controller.py", "procedure.py")

    def function(name):
        return {"source": programs, "command": ["python3", "functions.py", name]}

    positive = {"type": "integer", "minimum": 1, "maximum": 100}
    inputs = record(arrivals=positive, ticks=positive)
    parameters = {"kind": "parameters"}
    context = {"sources": {"parameters": parameters},
               "project": function("context"), "schema": inputs}
    observation = {
        "sources": {"request": {"kind": "request"}},
        "project": function("observe"), "schema": state, "delivery": "on_request",
    }
    stop = {
        "sources": {"seconds": {**parameters, "pointer": "/ticks"}},
        "compute": {"kind": "elapsed_system_time_at_least", "version": 1},
        "schedule": {"every": {"clock": "system", "seconds": 1}},
    }

    # Task
    latest = {"kind": "events", "name": "queue_tick", "take": "latest",
              "window": "measurement", "missing": "error"}
    task = register_definition(store, {
        "$schema": DEFINITION_SCHEMA,
        "kind": "Task",
        "spec": {
            "environment_interface": interface,
            "parameters": inputs, "context": context,
            "decisions": {"capacity": {
                "operations": ["choose_capacity"],
                "call_mode": "on_request",
                "value_schema": operation["arguments_schema"],
                "arguments_scope": function("scope"),
                "observe": observation,
            }},
            "stop": stop,
            "score": {
                "sources": {"parameters": parameters, "latest": latest},
                "compute": function("score"), "schema": state,
                "interpretation": {"objectives": {
                    "/completed": "maximize",
                    "/waiting": "minimize",
                }, "constraints": []},
            },
        },
    }, artifact_id="simcraft-interactive:task")["ref"]

    # TaskInstance
    initial = {"arrivals": 6, "ticks": 4}
    instance = register_definition(store, {
        "$schema": DEFINITION_SCHEMA,
        "kind": "TaskInstance",
        "spec": {
            "task": task,
            "parameters": initial,
            "background": {"prepare": [], "programs": {}, "checks": []},
        },
    }, artifact_id="simcraft-interactive:instance")["ref"]

    # Candidate
    candidates = {}
    for name, capacities in plans.items():
        binding = {
            "kind": "program", "decisions": ["capacity"],
            "program": {
                "source": programs,
                "command": ["python3", "controller.py"],
                "options_schema": record(capacities={"const": capacities}),
            },
            "options": {"capacities": capacities},
        }
        candidates[name] = register_definition(store, {
            "$schema": DEFINITION_SCHEMA,
            "kind": "Candidate",
            "spec": {"implementations": [{
                "task": task, "bindings": {"controller": binding},
            }]},
        }, artifact_id=key("candidate", name))["ref"]

    # Evaluation
    options = {"initial": initial, "task": task, "instance": instance}
    procedure = {
        "source": programs, "command": [sys.executable, "procedure.py"],
        "options_schema": record(**{k: {"const": v} for k, v in options.items()}),
    }
    evaluations = {}
    for name, candidate in candidates.items():
        evaluations[name] = register_definition(store, {
            "$schema": DEFINITION_SCHEMA,
            "kind": "Evaluation",
            "spec": {
                "environments": {"queue": environment},
                "instances": [instance],
                "participants": {"controller": candidate},
                "assignments": [{"participant": "controller",
                                 "instances": [instance]}],
                "procedure": procedure, "procedure_options": options,
                "permissions": function("permissions"),
                "trials": {}, "budget": {"limits": []}, "report": {},
            },
        }, artifact_id=key("evaluation", name))["ref"]

    return {name: {"interface": interface, "environment": environment,
                   "task": task, "instance": instance, "candidate": candidates[name],
                   "evaluation": evaluations[name]} for name in candidates}


def key(kind, name):
    suffix = "-" + name if name else ""
    return "simcraft-interactive:" + kind + suffix


def schedules():
    plans = {
        "early": [2, 2, 1, 1],
        "late":  [1, 1, 2, 2],
    }
    for capacities in plans.values():
        if (any(type(n) is not int for n in capacities)
                or sorted(capacities) != [1, 1, 2, 2]):
            raise ValueError("Each plan must double capacity for exactly two seconds.")
    return plans


def define(store, root=Path("catalog/simcraft_queue")):
    plans = schedules()
    interface, environment = register_system(store, root)
    return register_plans(store, root, interface, environment, plans)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", type=Path)
    args = parser.parse_args()
    print(json.dumps(define(args.store), indent=2))
