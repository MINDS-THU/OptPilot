"""Read-only scope checks for the bounded local shared Callback deployment.

Passing this check does not authorize a connection or establish native
readiness. Registration must independently bind the original confirmed system;
the controller must resolve and verify the actual providers before execution.
"""

from __future__ import annotations

from ._batch_support import _validate_support_snapshot
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database
from .definition_store import _validate_runtime_settings
from .schema_validation import ValidationIssue, ValidationResult, _json_path


def validate_shared_member(store, evaluation_ref, runtime, *, role, environment=None):
    """Check one fixed member using a single existing ledger snapshot.

    The initial scope has one Environment per Evaluation, direct Candidates,
    one Candidate backend when programs are present, and no budgets, trials,
    Background work, tools or periodic system-clock checks. This function does
    not create directories, freeze resources, resolve providers or allocate runs.
    """
    selected_name = selected_ref = None
    support = None
    try:
        with read_database(store) as db:
            document, validation = _validate_runtime_settings(db, runtime, evaluation_ref)
            if validation.valid:
                if role not in ("owner", "peer"):
                    support = ValidationResult(False, [ValidationIssue("$.role", "Choose owner or peer.")])
                else:
                    evaluation = document["spec"]
                    base = ("evaluation", "spec")
                    baseline = _validate_support_snapshot(
                        db, document, environment=environment, interactive=True,
                        shared_callback=role == "peer",
                    )
                    errors = list(baseline.errors)

                    def reject(path, message):
                        errors.append(ValidationIssue(_json_path(path), message))

                    environments = evaluation["environments"]
                    name = environment
                    if name is None and len(environments) == 1:
                        name = next(iter(environments))
                    if len(environments) != 1:
                        reject(base + ("environments",), "Local shared deployment requires exactly one Environment per member.")
                    if isinstance(name, str) and name in environments:
                        selected_name, selected_ref = name, environments[name]
                        selected = fixed_definition(db, selected_ref, "Environment")["spec"]
                        if selected["backends"]:
                            reject(base + ("environments", name), "Local shared Callback Environments cannot bind Backends.")
                        if role == "peer":
                            config = selected["config"]
                            if (not isinstance(config, dict) or set(config) != {"system_id"}
                                    or not isinstance(config["system_id"], str) or not config["system_id"]
                                    or "\0" in config["system_id"] or len(config["system_id"].encode()) > 512):
                                reject(base + ("environments", name), "A peer requires one fixed, nonempty system_id in its connect configuration.")
                    if evaluation["budget"]["limits"]:
                        reject(base + ("budget", "limits"), "Local shared deployment does not yet support budgets or shared usage allocation.")
                    if evaluation["trials"]:
                        reject(base + ("trials",), "Local shared deployment does not support Generator trials.")

                    members = set()
                    for ref in evaluation["instances"]:
                        instance = fixed_definition(db, ref, ("TaskInstance", "TaskSuite"))
                        members.update([ref] if instance["kind"] == "TaskInstance" else instance["spec"]["instances"])
                    tasks = set()
                    for ref in sorted(members):
                        instance = fixed_definition(db, ref, "TaskInstance")["spec"]
                        for field, value in instance["background"].items():
                            if value:
                                reject(("definitions", ref, "spec", "background", field),
                                       "Local shared deployment does not support Background work.")
                        tasks.add(instance["task"])
                    for ref in sorted(tasks):
                        task = fixed_definition(db, ref, "Task")["spec"]
                        for field in ("reward", "stop"):
                            if task.get(field, {}).get("schedule", {}).get("every", {}).get("clock") == "system":
                                reject(("definitions", ref, "spec", field, "schedule", "every"),
                                       "Shared system-clock schedules require coordinated exact checkpoints.")

                    selections = set()
                    for participant, ref in evaluation["participants"].items():
                        candidate = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
                        if candidate["kind"] != "Candidate":
                            reject(base + ("participants", participant), "Local shared deployment requires direct Candidates.")
                            continue
                        programs = any(binding["kind"] == "program"
                                       for implementation in candidate["spec"]["implementations"]
                                       for binding in implementation["bindings"].values())
                        settings = runtime["spec"]["participants"].get(participant, {})
                        path = ("runtime", "spec", "participants", participant)
                        if programs:
                            if set(settings) != {"candidate"}:
                                reject(path, "A program participant must select only its Candidate Backend.")
                            elif isinstance(settings["candidate"], str):
                                selections.add(settings["candidate"])
                        elif settings:
                            reject(path, "A value-only participant cannot select an unused Backend.")
                    backends = runtime["spec"]["backends"]
                    if len(selections) > 1 or set(backends) != selections:
                        reject(("runtime", "spec", "backends"),
                               "Local shared members support one Candidate Backend when needed; extra or tool Backends are unsupported.")
                    support = ValidationResult(not errors, errors)
    except FileNotFoundError as error:
        validation = ValidationResult(False, [ValidationIssue("$.evaluation", str(error))])
    return {
        "validation": validation.to_dict(),
        "support": support.to_dict() if support is not None else None,
        "supported": validation.valid and support is not None and support.valid,
        "environment": selected_name,
        "environment_ref": selected_ref,
    }
