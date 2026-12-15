"""Review and save a fixed value Candidate derived from legacy parameters."""

from __future__ import annotations

import json
from pathlib import Path

from ._content_identity import request_digest
from ._experiment_store import database, encode, read_database, transaction, version_row
from ._experiment_study import candidate_value
from .definition_store import (
    _LEGACY_CONVERSION_FORMAT,
    _VERSION,
    _definition_record,
    _read_record,
    _save_definition_record,
    _validate_artifact_id,
    _validate_links,
)
from .definition_validation import DEFINITION_SCHEMA

_PLAN_FORMAT = "optpilot.legacy-candidate-conversion-plan.v1"
_CANDIDATE_FIELDS = {"id", "kind", "name", "description", "format", "value", "dependencies", "fileRefs"}


def _legacy_spec(db, ref, kind):
    if not isinstance(ref, str) or _VERSION.fullmatch(ref) is None:
        raise ValueError(f"Expected a fixed legacy {kind} version ID.")
    row = version_row(db, ref)
    spec = json.loads(row["spec"])
    if (
        spec.get("kind") != kind
        or spec.get("id") != row["artifact"]
        or encode(spec) != row["spec"]
        or "v-" + request_digest(spec) != ref
    ):
        raise ValueError(f"Expected a verified saved legacy {kind} at {ref!r}.")
    return spec


def _plan(db, *, legacy_candidate, legacy_task, task, operation, artifact_id):
    candidate = _legacy_spec(db, legacy_candidate, "candidate")
    source_task = _legacy_spec(db, legacy_task, "task")
    if candidate.get("format") != "parameters" or not isinstance(candidate.get("value"), dict):
        raise ValueError(
            "Convert an authored legacy parameters Candidate. Program and agent Candidates need a new binding."
        )
    if candidate.get("fileRefs") or candidate.get("dependencies") or set(candidate) - _CANDIDATE_FIELDS:
        raise ValueError(
            "Candidate has files, dependencies, resource requirements or generation metadata. Author its new binding explicitly."
        )
    if source_task.get("decisionContract", {}).get("format") != "parameters":
        raise ValueError("The legacy Task must accept a parameters Candidate.")
    value = candidate_value(source_task, candidate)

    _, target = _read_record(db, task)
    if target["kind"] != "Task":
        raise ValueError("The target must be a fixed definition-v1 Task.")
    decisions = target["document"]["spec"]["decisions"]
    if len(decisions) != 1:
        raise ValueError(
            "The target Task must have one decision. Author bindings for multiple decisions explicitly."
        )
    decision_name, decision = next(iter(decisions.items()))
    if "map" in decision:
        raise ValueError("The target decision uses a value mapping function. Author its binding explicitly.")
    if not isinstance(operation, str) or not operation or operation not in decision["operations"]:
        raise ValueError("Choose an operation declared for the target decision.")
    document = {
        "$schema": DEFINITION_SCHEMA,
        "kind": "Candidate",
        "spec": {
            "implementations": [
                {
                    "task": task,
                    "bindings": {
                        decision_name: {
                            "kind": "value",
                            "decision": decision_name,
                            "value": value,
                            "invoke": {"when": "on_start", "operation": operation},
                        }
                    },
                }
            ]
        },
    }
    record = _definition_record(
        document,
        artifact_id,
        candidate["name"],
        legacy_conversion={
            "format": _LEGACY_CONVERSION_FORMAT,
            "legacy_task": legacy_task,
            "legacy_candidate": legacy_candidate,
        },
    )
    report = {
        "format": _PLAN_FORMAT,
        "ref": "v-" + request_digest(record),
        "artifact_id": record["id"],
        "name": record["name"],
        "legacy_conversion": record["legacy_conversion"],
        "defaulted_parameters": sorted(value.keys() - candidate["value"].keys()),
        "document": record["document"],
    }
    return record, {**report, "plan_id": "sha256:" + request_digest(report)}


def preview(
    store: str | Path, *, legacy_candidate: str, legacy_task: str, task: str, operation: str, artifact_id: str
) -> dict:
    """Read saved inputs in one snapshot and return a reviewable conversion plan."""
    with read_database(store) as db:
        record, report = _plan(
            db,
            legacy_candidate=legacy_candidate,
            legacy_task=legacy_task,
            task=task,
            operation=operation,
            artifact_id=artifact_id,
        )
        _validate_artifact_id(db, record)
        _validate_links(db, record["document"])
        return report


def apply(
    store: str | Path,
    *,
    legacy_candidate: str,
    legacy_task: str,
    task: str,
    operation: str,
    artifact_id: str,
    plan_id: str,
) -> dict:
    """Rebuild the reviewed plan and save the new fixed Candidate atomically."""
    if not (Path(store) / "experiments.sqlite3").is_file():
        raise FileNotFoundError("The project has no saved experiment ledger.")
    with database(store) as db, transaction(db):
        record, report = _plan(
            db,
            legacy_candidate=legacy_candidate,
            legacy_task=legacy_task,
            task=task,
            operation=operation,
            artifact_id=artifact_id,
        )
        if plan_id != report["plan_id"]:
            raise ValueError("The conversion differs from the reviewed plan. Run preview again.")
        return {**report, "version": _save_definition_record(db, record)}
