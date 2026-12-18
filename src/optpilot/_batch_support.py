"""Read-only support preflight for the bounded M2 batch executor.

This is an execution support check, not a new definition dialect. It neither
rewrites definitions nor describes/starts providers. The runtime must separately
check actual Adapter/backend capabilities, permissions and isolation before any
effects. Paths into fixed dependencies identify their canonical version.
"""

from __future__ import annotations

from ._definition_semantics import validate_runtime_links
from ._evaluation_store import fixed_definition
from ._experiment_store import database, read_database
from .definition_resources import verify_resource
from .definition_store import _read_record
from .function_runtime import _input_refs
from .schema_validation import ValidationIssue, ValidationResult, _json_path


def simulation_budget_meters(backend, description, *, procedure_description, function_description):
    """Expose only meters fully covered by the batch simulation broker.

    Procedure and Function executions do not use that broker's reservations.
    A meter declared on either path therefore cannot be enforced by this slice.
    Deployment review and every runner construction use the same boundary.
    """
    if not callable(getattr(backend, "budget_usage", None)):
        return {}
    unmetered_paths = procedure_description["meters"].keys() | function_description["meters"].keys()
    return {meter: spec for meter, spec in description["meters"].items()
            if spec["enforcement"] and meter not in unmetered_paths}


def joint_batch_count_scope(db, evaluation, runtime, environment):
    """Restrict joint simulation/Function counting to one independent value participant."""
    from ._docker_execution_contract import EXECUTION_COUNT_METER

    if (len(evaluation["participants"]) != 1 or evaluation["trials"]
            or runtime["spec"]["backends"] or any(runtime["spec"]["participants"].values())
            or not evaluation["budget"]["limits"]
            or any(limit["meter"] != EXECUTION_COUNT_METER for limit in evaluation["budget"]["limits"])):
        return False
    names = evaluation["environments"]
    if environment is None and len(names) == 1:
        environment = next(iter(names))
    if not isinstance(environment, str) or environment not in names:
        return False
    selected = fixed_definition(db, names[environment], "Environment")["spec"]
    config = selected["config"]
    if (selected["mode"] != "create" or not isinstance(config, dict)
            or not isinstance(config.get("backend"), str) or set(selected["backends"]) != {config["backend"]}):
        return False
    candidate = fixed_definition(db, next(iter(evaluation["participants"].values())), ("Candidate", "CandidateGenerator"))
    return candidate["kind"] == "Candidate" and all(
        binding["kind"] == "value" for implementation in candidate["spec"]["implementations"]
        for binding in implementation["bindings"].values())


def batch_budget_meters(store, evaluation_ref, runtime, backend, description, *, procedure_description,
                       function_backend, function_description, environment=None, tool_backends=None):
    """Combine count coverage only when both execution paths can reserve and settle it."""
    from ._docker_execution_contract import EXECUTION_COUNT_METER

    meters = simulation_budget_meters(backend, description, procedure_description=procedure_description,
                                      function_description=function_description)
    if (tool_backends is not None or not callable(getattr(backend, "budget_usage", None))
            or not callable(getattr(function_backend, "budget_usage", None))
            or EXECUTION_COUNT_METER in procedure_description["meters"]):
        return meters
    simulation = description["meters"].get(EXECUTION_COUNT_METER)
    functions = function_description["meters"].get(EXECUTION_COUNT_METER)
    if simulation is None or functions is None or simulation["unit"] != "executions" or functions["unit"] != "executions":
        return meters
    with read_database(store) as db:
        evaluation = fixed_definition(db, evaluation_ref, "Evaluation")["spec"]
        if not joint_batch_count_scope(db, evaluation, runtime, environment):
            return meters
    modes = [mode for mode in simulation["enforcement"] if mode in functions["enforcement"]]
    if modes:
        meters[EXECUTION_COUNT_METER] = {"unit": "executions", "enforcement": modes}
    return meters


def local_batch_budget_meters(db, evaluation, runtime, environment):
    """Read fixed count eligibility; actual builtin identity is checked at review."""
    from ._docker_execution_contract import EXECUTION_COUNT_METER

    if (not evaluation["budget"]["limits"] or runtime["spec"]["backends"]
            or any(runtime["spec"]["participants"].values())):
        return {}
    environments = evaluation["environments"]
    if environment is None and len(environments) == 1:
        environment = next(iter(environments))
    if not isinstance(environment, str) or environment not in environments:
        return {}
    selected = fixed_definition(db, environments[environment], "Environment")["spec"]
    config = selected["config"]
    if (selected["mode"] != "create" or not isinstance(config, dict)
            or not isinstance(config.get("backend"), str) or config["backend"] not in selected["backends"]):
        return {}
    fixed = selected["backends"][config["backend"]]
    options = fixed["config"]
    required = {"state_dir", "resource_store", "image_id", "docker_command", "timeout_seconds", "max_output_bytes"}
    if (fixed["credentials"] != {} or not isinstance(options, dict)
            or not required <= options.keys() or options.keys() - required - {"meter_execution_count"}
            or options.get("meter_execution_count") is not True
            or fixed["adapter"]["command"][1:] != ["-m", "optpilot.docker_execution_backend"]):
        return {}
    return {EXECUTION_COUNT_METER: {"unit": "executions", "enforcement": ["admission", "hard"]}}


def validate_batch_support(store, evaluation_ref, runtime_envelope, *, environment=None, budget_meters=None):
    """Check stored definitions for one create-mode system and managed values.

    ``environment`` selects an authored Environment name, including an empty
    name; omission requires exactly one declared name. All selectable instances
    (including TaskSuite members) are checked. Only implementations for those
    Tasks will run. Other declarations remain untouched. Runtime role links are
    checked using the ordinary canonical definition validator.
    """
    return _validate_support(store, evaluation_ref, runtime_envelope, environment=environment, interactive=False,
                             budget_meters=budget_meters)


def validate_interaction_support(store, evaluation_ref, runtime_envelope, *, environment=None, background_provider=False,
                                 generator_provider=False, shared_callback=False, budget_meters=None):
    """Check direct programs with request-scoped or continuous observations.

    The serial callback runner uses one created external-clock system. It can
    mix on_start values and ProgramBindings and use source records for continuous
    observations. Reward and Stop accept start and record triggers, and Reward
    accepts an end trigger.
    """
    return _validate_support(store, evaluation_ref, runtime_envelope, environment=environment, interactive=True,
                             background_provider=background_provider, generator_provider=generator_provider,
                             shared_callback=shared_callback, budget_meters=budget_meters)


def _validate_support(store, evaluation_ref, runtime_envelope, *, environment, interactive, background_provider=False,
                      generator_provider=False, budget_meters=None, shared_callback=False):
    with database(store) as db:
        db.execute("BEGIN")
        try:
            document = fixed_definition(db, evaluation_ref, "Evaluation")
            links = validate_runtime_links(
                runtime_envelope, document,
                resolve_version=lambda ref: _read_record(db, ref)[1]["document"],
                resolve_resource=lambda resource: verify_resource(db, resource),
            )
        except ValueError as error:
            return ValidationResult(False, [ValidationIssue("$.evaluation", str(error))])
        if not links.valid:
            return links
        return _validate_support_snapshot(db, document, environment=environment, interactive=interactive,
                                          background_provider=background_provider, generator_provider=generator_provider,
                                          budget_meters=budget_meters, shared_callback=shared_callback)


def _validate_support_snapshot(db, document, *, environment, interactive, background_provider=False,
                               generator_provider=False, budget_meters=None, shared_callback=False):
    """Check runner scope in the same snapshot as the validated fixed inputs."""
    errors = []
    profile = "PR06" if interactive else "M2"

    def reject(path, message):
        errors.append(ValidationIssue(_json_path(path), message.replace("M2", profile)))

    evaluation = document["spec"]
    base = ("evaluation", "spec")
    names = evaluation["environments"]
    if environment is None:
        if len(names) != 1:
            reject(base + ("environments",), "M2 requires one explicitly selected Environment; selection is ambiguous or absent.")
        else:
            environment = next(iter(names))
    elif not isinstance(environment, str) or environment not in names:
        reject(base + ("environments",), "Selected Environment name is not declared in this Evaluation.")
    selected = None
    if isinstance(environment, str) and environment in names:
        selected = fixed_definition(db, names[environment], "Environment")["spec"]
        if selected["mode"] != ("connect" if shared_callback else "create"):
            reject(base + ("environments", environment), "The shared callback host requires mode=connect."
                   if shared_callback else "M2 requires mode=create for one independent system; connect is unsupported.")
    if evaluation["trials"] and not generator_provider:
        reject(base + ("trials",), "Generator trials require an explicitly configured interactive provider.")
    for index, limit in enumerate(evaluation["budget"]["limits"]):
        meter, enforcement = limit["meter"], limit["enforcement"]
        if generator_provider and meter == "trial_count":
            continue
        if meter not in ("trial_count", "wall_time_seconds") and budget_meters:
            if enforcement in budget_meters.get(meter, {}).get("enforcement", []):
                if not interactive or len(evaluation["participants"]) <= 1:
                    continue
                reject(base + ("budget", "limits", index), "Shared FunctionRef cumulative metering requires confirmed participant allocation.")
                continue
        if not interactive:
            message = "M2 does not enforce this budget limit."
        elif meter == "trial_count":
            message = "Interactive trial-count limits require an explicitly configured Generator provider."
        elif meter == "wall_time_seconds" and enforcement == "hard":
            message = "A hard wall-time deadline requires the interaction runner to stop all work in its scope and confirm cleanup."
        elif meter == "wall_time_seconds":
            message = "A wall-time admission deadline requires the interaction runner to estimate each new work item in its scope."
        else:
            message = "The interaction runner does not reserve or settle this cumulative budget meter."
        reject(base + ("budget", "limits", index), message)

    def sources(projection, path, *, has_request_trigger=False):
        allowed_kinds = {"parameters", "events", "calls"}
        if has_request_trigger:
            allowed_kinds.add("request")
        for alias, source in projection["sources"].items():
            if source["kind"] not in allowed_kinds:
                reject(path + ("sources", alias), "M2 initial-check/context/score inputs do not provide request or feedback Sources.")
            if source.get("window") == "interval":
                reject(path + ("sources", alias, "window"), "M2 does not schedule interval Sources.")

    members = set()
    for ref in evaluation["instances"]:
        definition = fixed_definition(db, ref, ("TaskInstance", "TaskSuite"))
        members.update([ref] if definition["kind"] == "TaskInstance" else definition["spec"]["instances"])
    tasks = {}
    for ref in sorted(members):
        instance = fixed_definition(db, ref, "TaskInstance")["spec"]
        path = ("definitions", ref, "spec", "background")
        background = instance["background"]
        if background["programs"]:
            if not interactive or not background_provider:
                reject(path + ("programs",), "BackgroundPrograms require an explicitly configured trusted interactive provider.")
            else:
                for name, program in background["programs"].items():
                    program_path = path + ("programs", name)
                    sources(program["context"], program_path + ("context",))
                    decision = program["decision"]
                    if decision["call_mode"] != "proactive":
                        reject(program_path + ("decision", "call_mode"), "Background request handling is unsupported.")
                    if decision["observe"].get("delivery", "on_request") == "continuous":
                        reject(program_path + ("decision", "observe", "delivery"), "Continuous background observation is unsupported.")
                    if "response" in decision:
                        reject(program_path + ("decision", "response"), "Background business feedback projections are unsupported.")
        if background["prepare"] and not interactive:
            reject(path + ("prepare",), "M2 does not execute Background.prepare.")
        if interactive:
            for index, preparation in enumerate(background["prepare"]):
                if _input_refs(preparation["arguments"]):
                    reject(path + ("prepare", index, "arguments"),
                           "The callback runtime cannot grant call-specific access to preparation argument resources.")
        for index, check in enumerate(background["checks"]):
            check_path = path + ("checks", index)
            if "schedule" in check:
                if not interactive:
                    reject(check_path + ("schedule",), "M2 allows initial ConditionChecks only; schedules are unsupported.")
                elif check["schedule"].get("every", {}).get("clock") == "system":
                    reject(check_path + ("schedule", "every"), "Periodic system-clock schedules require exact provider checkpoints.")
            sources(check, check_path, has_request_trigger=interactive and any(
                trigger["kind"] == "request" for trigger in check.get("schedule", {}).get("on", [])))
        task_ref = instance["task"]
        if task_ref in tasks:
            continue
        task = fixed_definition(db, task_ref, "Task")["spec"]
        tasks[task_ref] = task
        path = ("definitions", task_ref, "spec")
        if selected is not None and task["environment_interface"] != selected["environment_interface"]:
            reject(path + ("environment_interface",), "Task and selected Environment require the same fixed EnvironmentInterface version.")
        for field in ("reward", "stop"):
            if field not in task:
                continue
            if not interactive:
                reject(path + (field,), f"M2 does not schedule Task.{field}.")
            elif task[field]["schedule"].get("every", {}).get("clock") == "system":
                schedule = task[field]["schedule"]
                exact_stop = (interactive and not shared_callback and field == "stop"
                    and selected is not None and selected["mode"] == "create"
                    and set(schedule) == {"every"}
                    and set(schedule["every"]) == {"clock", "seconds"})
                if not exact_stop:
                    reject(path + (field, "schedule", "every"),
                           "Periodic system-clock schedules require exact provider checkpoints.")
        for field in ("context", "score"):
            sources(task[field], path + (field,))
        if interactive:
            for name, decision in task["decisions"].items():
                projection_path = path + ("decisions", name, "observe")
                for alias, source in decision["observe"]["sources"].items():
                    if source.get("window") == "interval":
                        reject(projection_path + ("sources", alias, "window"), "PR06 does not schedule interval Sources.")
    for participant, ref in evaluation["participants"].items():
        candidate = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
        if candidate["kind"] != "Candidate":
            if not generator_provider:
                reject(base + ("participants", participant), "Candidate generators require an explicitly configured interactive provider.")
            continue
        for index, implementation in enumerate(candidate["spec"]["implementations"]):
            task = tasks.get(implementation["task"])
            if task is None:
                continue
            for name, binding in implementation["bindings"].items():
                path = ("definitions", ref, "spec", "implementations", index, "bindings", name)
                if binding["kind"] == "program" and interactive:
                    continue
                if binding["kind"] != "value":
                    reject(path, "M2 supports fixed ValueBindings only; ProgramBindings are unsupported.")
                elif binding["invoke"]["when"] != "on_start":
                    reject(path + ("invoke",), "M2 supports on_start invocation only.")
                elif task["decisions"][binding["decision"]]["call_mode"] not in ("proactive", "both"):
                    reject(path + ("decision",), "M2 supports proactive decisions only.")
    return ValidationResult(not errors, errors)


def require_interaction_support(store, evaluation_ref, runtime_envelope, *, environment=None, background_provider=False,
                                generator_provider=False, shared_callback=False, budget_meters=None):
    result = validate_interaction_support(store, evaluation_ref, runtime_envelope, environment=environment,
                                          background_provider=background_provider, generator_provider=generator_provider,
                                          shared_callback=shared_callback, budget_meters=budget_meters)
    if not result.valid:
        raise ValueError("Unsupported PR06 interaction inputs: " + "; ".join(
            f"{issue.path}: {issue.message}" for issue in result.errors
        ))


def require_batch_support(store, evaluation_ref, runtime_envelope, *, environment=None, budget_meters=None):
    """Raise with concrete unsupported paths before the executor produces effects."""
    result = validate_batch_support(store, evaluation_ref, runtime_envelope, environment=environment,
                                    budget_meters=budget_meters)
    if not result.valid:
        raise ValueError("Unsupported M2 batch inputs: " + "; ".join(
            f"{issue.path}: {issue.message}" for issue in result.errors
        ))
