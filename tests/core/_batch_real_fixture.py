"""Build canonical M2 job-shop definitions from actual fixed executable bytes.

The caller supplies its real backend and Adapter/host composition. This helper
does not start a host, invoke Docker, synthesize call records or fill in scores.
Expected makespans are assertions for the eventual integration test only.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile

import yaml

from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/definition-v1/batch-job-shop"
SIMULATOR_SHA256 = "11f3179eadfeefb9ec934425f262d5bf7b7b914ccb6283d38ca6efb8ecb901cb"
CASE_SHA256 = "81e09994539b8b3607cd416d560b31ab2603698d07855536e9d69a1ad1429805"
WEIGHTS = {
    "shortest_first": {"remaining_work_weight": 0, "processing_time_weight": -1,
                       "machine_ready_weight": 0, "job_ready_weight": 0},
    "longest_first": {"remaining_work_weight": 0, "processing_time_weight": 1,
                      "machine_ready_weight": 0, "job_ready_weight": 0},
}


def _closed(properties, *, required=None):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required, "additionalProperties": False}


def job_shop_schemas():
    """Fresh contract values for provider startup and the fixed definitions."""
    operation = _closed({"machine": {"type": "integer", "minimum": 0}, "duration": {"type": "integer", "minimum": 1}})
    problem = _closed({
        "name": {"type": "string"}, "machine_count": {"type": "integer", "minimum": 1},
        "lower_bound": {"type": "number", "exclusiveMinimum": 0}, "due_date": {"type": "number", "minimum": 0},
        "jobs": {"type": "array", "minItems": 1, "items": {"type": "array", "minItems": 1, "items": operation}},
    })
    weights = _closed({name: {"type": "number", "minimum": -1, "maximum": 1} for name in WEIGHTS["shortest_first"]})
    metrics = _closed({name: {"type": "number", "minimum": 0} for name in (
        "makespan", "normalized_makespan", "tardiness", "utilization", "feasible", "operation_count")})
    score = _closed({"makespan": {"type": "number", "minimum": 0}, "sample_count": {"type": "integer", "minimum": 1}})
    options = _closed({"initial": deepcopy(problem), "task": {"type": "string"}, "instance": {"type": "string"}})
    return {"problem": problem, "weights": weights, "metrics": metrics, "score": score, "procedure_options": options}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _files(directory, *, include_cache=False):
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Fixture bundles must contain ordinary files/directories.")
        if path.is_file():
            if not include_cache and (path.suffix == ".pyc" or "__pycache__" in path.parts):
                continue
            data = path.read_bytes()
            result[path.relative_to(directory).as_posix()] = {"sha256": _digest(data), "bytes": len(data)}
    return result


def fixture_provenance():
    """Verify unchanged originals and genuine vendored PyYAML source/license."""
    manifest = json.loads((FIXTURE / "provenance.json").read_text())
    expected = {"simulator.py": SIMULATOR_SHA256, "ft06_small.yaml": CASE_SHA256}
    for name, digest in expected.items():
        source = manifest["originals"][name]
        data = (ROOT / source["path"]).read_bytes()
        if source["sha256"] != digest or _digest(data) != digest or len(data) != source["bytes"]:
            raise ValueError("Original source hash changed unexpectedly: " + source["path"])
        if (FIXTURE / "environment" / name).read_bytes() != data:
            raise ValueError("Fixture copy differs from unchanged original: " + name)
    for name, source in manifest["vendored"]["files"].items():
        data = (FIXTURE / "environment" / name).read_bytes()
        if _digest(data) != source["sha256"] or len(data) != source["bytes"]:
            raise ValueError("Vendored PyYAML bytes differ from provenance: " + name)
    for name, source in manifest["authored_files"].items():
        data = (FIXTURE / name).read_bytes()
        if _digest(data) != source["sha256"] or len(data) != source["bytes"]:
            raise ValueError("Authored fixture bytes differ from provenance: " + name)
    manifest["fixture_files"] = {name: _files(FIXTURE / name) for name in ("environment", "functions", "procedure")}
    return manifest


def freeze_job_shop_sources(store, *, compose_environment=None):
    """Freeze real worker/functions/procedure; optionally compose trusted host files.

    ``compose_environment(path)`` may add the Adapter entrypoint/runtime bundle
    to the temporary worker directory. Existing fixture bytes must remain exact.
    Files are copied as bytes, avoiding cloud-sync executable-mode artifacts.
    """
    provenance = fixture_provenance()
    sources = {}
    for name in ("environment", "functions", "procedure"):
        with tempfile.TemporaryDirectory(prefix="optpilot-job-shop-" + name + "-") as temporary:
            staging = Path(temporary)
            for relative in provenance["fixture_files"][name]:
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((FIXTURE / name / relative).read_bytes())
            if name == "environment" and compose_environment is not None:
                compose_environment(staging)
            actual = _files(staging, include_cache=True)
            for relative, expected in provenance["fixture_files"][name].items():
                if actual.get(relative) != expected:
                    raise ValueError("Host composition changed fixed fixture bytes: " + relative)
            sources[name] = freeze_directory(store, staging)
            provenance["fixture_files"][name] = actual
    return {"sources": sources, "initial": yaml.safe_load((FIXTURE / "environment/ft06_small.yaml").read_text()),
            "provenance": provenance, "schemas": job_shop_schemas()}


def _document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


def build_batch_job_shop(
    store, *, backend_binding, adapter_program, procedure_program=None,
    compose_environment=None, procedure_backend_binding=None, artifact_prefix="batch-job-shop", budget_limits=(),
):
    """Register genuine fixed definitions; callbacks provide real host choices.

    backend_binding(store) returns the simulation BackendBinding.
    adapter_program(source_ref) returns its ProgramRef on the composed worker
    source. procedure_program(source_ref) can select the trusted host's fixed
    interpreter; its default runs procedure.py using Python. Each ProgramRef
    must retain the exact supplied source. procedure_backend_binding(store), if
    supplied, is returned as trusted startup metadata, never a new RuntimeSettings
    field. Managed ValueBindings need no participant candidate backend.
    """
    assets = freeze_job_shop_sources(store, compose_environment=compose_environment)
    sources, schemas, initial = assets["sources"], assets["schemas"], assets["initial"]
    simulation = backend_binding(store)
    adapter = adapter_program(deepcopy(sources["environment"]))
    procedure = (procedure_program(deepcopy(sources["procedure"])) if procedure_program is not None else {
        "source": deepcopy(sources["procedure"]), "command": ["python", "procedure.py"],
        "options_schema": deepcopy(schemas["procedure_options"]),
    })
    for label, program in (("environment", adapter), ("procedure", procedure)):
        if program.get("source") != sources[label]:
            raise ValueError(label + " ProgramRef must use the exact supplied frozen source.")
    functions = {name: {"source": deepcopy(sources["functions"]), "command": ["python", "functions.py", name]}
                 for name in ("context", "arguments_scope", "permissions", "score")}
    refs, documents = {}, {}

    def save(name, kind, spec):
        document = _document(kind, spec)
        record = register_definition(store, document, artifact_id=artifact_prefix + ":" + name)
        refs[name], documents[name] = record["ref"], document
        return record["ref"]

    interface = save("interface", "EnvironmentInterface", {"operations": {"evaluate": {
        "call_mode": "proactive", "arguments_schema": schemas["weights"], "result_schema": schemas["metrics"],
    }}, "events": {}})
    environment = save("environment", "Environment", {
        "environment_interface": interface, "implementation": adapter, "mode": "create",
        "config": {"backend": "simulation", "worker_command": ["python", "worker.py"], "resource_pointers": []},
        "backends": {"simulation": simulation},
    })
    projection = {"sources": {}, "project": functions["context"], "schema": {"type": "null"}}
    task = save("task", "Task", {
        "environment_interface": interface, "parameters": schemas["problem"],
        "decisions": {"dispatch": {"operations": ["evaluate"], "arguments_scope": functions["arguments_scope"],
            "value_schema": schemas["weights"], "call_mode": "proactive", "observe": deepcopy(projection)}},
        "context": projection,
        "score": {"sources": {"calls": {"kind": "calls", "name": "evaluate", "take": "history",
            "window": "measurement", "origin": "measurement"}}, "compute": functions["score"],
            "schema": schemas["score"], "interpretation": {"objectives": {"/makespan": "minimize"}, "constraints": []}},
    })
    instance = save("instance", "TaskInstance", {"task": task, "parameters": initial,
        "background": {"prepare": [], "checks": [], "programs": {}}})
    participants = {}
    for name, weights in WEIGHTS.items():
        participants[name] = save(name, "Candidate", {"implementations": [{"task": task, "bindings": {
            "fixed": {"kind": "value", "decision": "dispatch", "value": deepcopy(weights),
                      "invoke": {"when": "on_start", "operation": "evaluate"}},
        }}]})
    save("evaluation", "Evaluation", {
        "instances": [instance], "participants": participants,
        "assignments": [{"participant": name, "instances": [instance]} for name in participants],
        "procedure": procedure, "procedure_options": {"initial": initial, "task": task, "instance": instance},
        "environments": {"job_shop": environment}, "permissions": functions["permissions"],
        "trials": {}, "budget": {"limits": list(budget_limits)}, "report": {},
    })
    runtime = _document("RuntimeSettings", {"backends": {}, "participants": {}})
    metadata = None if procedure_backend_binding is None else procedure_backend_binding(store)
    return {**assets, "refs": refs, "documents": documents, "runtime": runtime, "functions": functions,
            "procedure_backend_binding": metadata, "simulation_backend_binding": simulation,
            "expected_makespan": deepcopy(assets["provenance"]["expected_makespan"])}
