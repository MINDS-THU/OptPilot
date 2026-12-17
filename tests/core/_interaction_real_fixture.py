"""Author the bounded PR06 fixture from actual callback, Candidate and function code."""

from copy import deepcopy
from pathlib import Path
import shutil
import tempfile

from interactive_job_shop_fixture import FIXTURE, INITIAL, INITIALIZATION_SCHEMA, register_interactive_environment
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def closed(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _service_environment(store, environment):
    """Freeze a separate model variant; the baseline job shop remains unchanged."""
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory)
        shutil.copy2(FIXTURE / "environment" / "model.py", staged / "model.py")
        for name in ("adapter.py", "service_model.py"):
            shutil.copy2(FIXTURE / "service-environment" / name, staged / name)
        source = freeze_directory(store, staged)
    program = {"source": source, "command": ["python3", "adapter.py"], "options_schema": {"type": "null"}}
    document = {"$schema": DEFINITION_SCHEMA, "kind": "Environment", "spec": {
        "environment_interface": environment["interface"], "implementation": program,
        "mode": "create", "config": {}, "backends": {}}}
    ref = register_definition(store, document, artifact_id="interactive-job-shop-service-environment")["ref"]
    return {**environment, "environment": ref, "program": program}


def build_interactive_job_shop(store, *, candidate_backend_binding, scenario="baseline"):
    if scenario not in ("baseline", "candidate-services"):
        raise ValueError("Unknown interactive job-shop scenario.")
    environment = register_interactive_environment(store)
    sources = {name: freeze_directory(store, FIXTURE / ("service-candidate" if name == "candidate" and scenario == "candidate-services" else name))
               for name in ("candidate", "procedure", "functions")}
    functions = {name: {"source": sources["functions"], "command": ["python3", "functions.py", name]}
                 for name in ("context", "observe", "map_dispatch", "scope", "response", "permissions", "score")}
    if scenario == "candidate-services":
        environment = _service_environment(store, environment)
        functions["permissions"] = {"source": freeze_directory(store, FIXTURE / "service-functions"),
                                    "command": ["python3", "permissions.py"]}
    refs, documents = {}, {}

    def save(name, kind, spec):
        document = {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}
        refs[name] = register_definition(store, document, artifact_id="interactive:" + name)["ref"]
        documents[name] = document
        return refs[name]

    context_schema = closed({"machines": {"type": "array", "items": {"type": "string"}}})
    response = {"sources": {"feedback": {"kind": "feedback"}}, "project": functions["response"], "schema": {"type": ["object", "null"]}}
    observe = {"sources": {"request": {"kind": "request"}, "temperature": {"kind": "events", "name": "temperature",
        "take": "latest", "window": "system"}}, "project": functions["observe"],
        "schema": closed({"job": {"type": "string"}, "temperature": {"type": "number"}}), "delivery": "on_request"}
    task = save("task", "Task", {"environment_interface": environment["interface"], "parameters": {"type": "null"},
        "context": {"sources": {}, "project": functions["context"], "schema": context_schema},
        "decisions": {
            "dispatching": {"operations": ["dispatch"], "arguments_scope": functions["scope"], "map": functions["map_dispatch"],
                "value_schema": closed({"machine": {"enum": ["M1", "M2"]}}), "call_mode": "on_request", "observe": observe,
                "response": response, "information_group": "controller"},
            "speed": {"operations": ["set_speed"], "arguments_scope": functions["scope"], "value_schema": closed({
                "machine": {"enum": ["M1", "M2"]}, "speed": {"type": "number", "exclusiveMinimum": 0, "maximum": 2}}),
                "call_mode": "proactive", "observe": {"sources": {}, "project": functions["context"], "schema": context_schema},
                "response": deepcopy(response), "information_group": "controller"}},
        "score": {"sources": {"dispatches": {"kind": "calls", "name": "dispatch", "take": "history", "window": "measurement", "origin": "measurement"}},
            "compute": functions["score"], "schema": closed({"makespan": {"type": "number", "minimum": 0}, "completed": {"type": "integer", "minimum": 0}}),
            "interpretation": {"objectives": {"/makespan": "minimize"}, "constraints": []}}})
    instance = save("instance", "TaskInstance", {"task": task, "parameters": None, "background": {"prepare": [], "checks": [], "programs": {}}})
    candidate = save("candidate", "Candidate", {"implementations": [{"task": task, "bindings": {"controller": {"kind": "program",
        "decisions": ["dispatching", "speed"], "program": {"source": sources["candidate"], "command": ["python3", "controller.py"],
            "options_schema": {"type": "null"}}, "options": None}}}]})
    procedure_options = closed({"initial": INITIALIZATION_SCHEMA, "task": {"type": "string"}, "instance": {"type": "string"},
                                "horizon": {"type": "number", "exclusiveMinimum": 0}})
    save("evaluation", "Evaluation", {"instances": [instance], "participants": {"controller": candidate},
        "assignments": [{"participant": "controller", "instances": [instance]}], "procedure": {"source": sources["procedure"],
            "command": ["python3", "procedure.py"], "options_schema": procedure_options},
        "procedure_options": {"initial": deepcopy(INITIAL), "task": task, "instance": instance, "horizon": 20},
        "environments": {"factory": environment["environment"]}, "permissions": functions["permissions"], "trials": {},
        "budget": {"limits": []}, "report": {}})
    runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": {
        "backends": {"candidate": candidate_backend_binding(store)}, "participants": {"controller": {"candidate": "candidate"}}}}
    return {"refs": refs, "documents": documents, "runtime": runtime, "functions": functions,
            "initialization_schema": INITIALIZATION_SCHEMA, "environment": environment}


METERED_START_PROCEDURE = '''\
import json
import sys

def read():
    return json.loads(sys.stdin.readline())

def service(identity, method, params):
    print(json.dumps({"id": identity, "method": method, "params": params}), flush=True)
    while True:
        response = read()
        if response["id"] == identity and response["outcome"] != "unconfirmed":
            return response

start = read()
params = {"participant": "controller", "candidate": start["evaluation"]["participants"]["controller"],
          "task": start["options"]["task"]}
first = service("first", "start_candidate", params)
assert first["outcome"] == "ok", first
denied = service("over-limit", "start_candidate", params)
assert denied["outcome"] == "rejected" and denied["error"]["code"] == "permission_denied", denied
'''
