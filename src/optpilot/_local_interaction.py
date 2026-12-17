"""Exact builtin deployment for the local, independent Callback profile.

RuntimeSettings remain authored fixed inputs. In particular, their Candidate
provider state directory is never replaced by the application's controller
directory. No authored program is started while resolving or reviewing it.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import math
import os
from pathlib import Path
import shutil

from ._content_identity import canonical_json_bytes, request_digest
from ._docker_execution_contract import EXECUTION_COUNT_METER
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database


_CAPS = {"timeoutSeconds": "timeout_seconds", "maxLineBytes": "max_line_bytes",
         "maxStderrBytes": "max_stderr_bytes", "maxMessages": "max_messages",
         "maxJournalBytes": "max_journal_bytes"}


def candidate_options(raw):
    """Validate the operator's independent Candidate Docker configuration."""
    from .local_evaluation import _text

    required = {"imageId", *_CAPS}
    optional = {"dockerCommand", "nativeEngineReads", "meterExecutionCount"}
    if not isinstance(raw, dict) or not required <= raw.keys() or raw.keys() - required - optional:
        raise ValueError("Candidate deployment requires imageId and all five channel/runtime caps.")
    native_reads = raw.get("nativeEngineReads", False)
    if type(native_reads) is not bool:
        raise ValueError("Candidate nativeEngineReads must be a boolean.")
    execution_count = raw.get("meterExecutionCount", False)
    if type(execution_count) is not bool:
        raise ValueError("Candidate meterExecutionCount must be a boolean.")
    image = raw["imageId"]
    if not isinstance(image, str) or len(image) != 71 or not image.startswith("sha256:") or any(
            char not in "0123456789abcdef" for char in image[7:]):
        raise ValueError("Candidate imageId must be an immutable sha256 image reference.")
    timeout = raw["timeoutSeconds"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
        raise ValueError("Candidate timeoutSeconds must be finite, greater than 0 and at most 86400.")
    ranges = {"maxLineBytes": (256, 1048576), "maxStderrBytes": (256, 262144),
              "maxMessages": (1, 100000), "maxJournalBytes": (1024, 67108864)}
    for name, (minimum, maximum) in ranges.items():
        if type(raw[name]) is not int or not minimum <= raw[name] <= maximum:
            raise ValueError(f"Candidate {name} must be an integer between {minimum} and {maximum}.")
    command = _text(raw.get("dockerCommand", "docker"), "Candidate dockerCommand", 4096)
    if "\n" in command or "\r" in command:
        raise ValueError("Candidate dockerCommand must name one executable.")
    executable = shutil.which(command)
    if executable is None:
        raise ValueError("The selected Candidate Docker executable is unavailable.")
    return {"image_id": image, "docker_command": str(Path(executable).absolute()),
            **({"native_engine_reads": True} if native_reads else {}),
            **({"meter_execution_count": True} if execution_count else {}),
            **{target: raw[source] for source, target in _CAPS.items()}}


def local_budget_meters(db, evaluation, runtime, environment):
    """Determine static count eligibility from fixed inputs before inspecting providers."""
    if not evaluation["budget"]["limits"]:
        return {}
    environments = evaluation["environments"]
    if environment is None and len(environments) == 1:
        environment = next(iter(environments))
    if not isinstance(environment, str) or environment not in environments or len(evaluation["participants"]) > 1 or evaluation["trials"]:
        return {}
    selected = fixed_definition(db, environments[environment], "Environment")["spec"]
    if selected["mode"] != "create" or selected["backends"]:
        return {}
    for participant, ref in evaluation["participants"].items():
        candidate = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
        if candidate["kind"] != "Candidate":
            return {}
        if any(binding["kind"] == "program" for implementation in candidate["spec"]["implementations"]
                for binding in implementation["bindings"].values()):
            settings = runtime["spec"]["participants"].get(participant, {})
            backends = runtime["spec"]["backends"]
            selected = settings.get("candidate")
            if set(settings) != {"candidate"} or not isinstance(selected, str) or set(backends) != {selected}:
                return {}
            fixed = backends[selected]
            config = fixed["config"]
            if (fixed["credentials"] != {} or not isinstance(config, dict)
                    or config.get("meter_execution_count") is not True
                    or fixed["adapter"]["command"][1:] != ["-m", "optpilot.candidate_runtime"]):
                return {}
    return {EXECUTION_COUNT_METER: {"unit": "executions", "enforcement": ["hard", "admission"]}}


def support_errors(store, evaluation_ref, runtime, environment, deployment):
    """Restrict local deployment, without weakening general interaction support."""
    from .local_evaluation import _issue

    errors = []
    with read_database(store) as db:
        evaluation = fixed_definition(db, evaluation_ref, "Evaluation")["spec"]
        from ._local_generator import deployment_errors, has_generators, static_errors

        if has_generators(db, evaluation):
            return [*static_errors(db, evaluation, runtime, environment), *deployment_errors(deployment)]
        if isinstance(deployment, dict) and "generator" in deployment:
            errors.append(_issue("$.deployment.generator", "An Evaluation without Generators cannot select a Generator deployment."))
        refs = evaluation["environments"]
        name = environment if environment is not None else next(iter(refs))
        selected = fixed_definition(db, refs[name], "Environment")["spec"]
        if selected["mode"] != "create" or selected["backends"]:
            errors.append(_issue("$.evaluation.spec.environments", "Local interaction requires an independent create Callback Environment without Backend bindings."))
        if evaluation["trials"]:
            errors.append(_issue("$.evaluation.spec.trials", "Local interaction does not support Generator trials."))
        function_count = _meter_enabled(deployment, "functions")
        candidate_count = _meter_enabled(deployment, "candidate")
        if evaluation["budget"]["limits"]:
            meters = local_budget_meters(db, evaluation, runtime, environment)
            for index, limit in enumerate(evaluation["budget"]["limits"]):
                if limit["enforcement"] not in meters.get(limit["meter"], {}).get("enforcement", []):
                    errors.append(_issue(f"$.evaluation.spec.budget.limits[{index}]", "Local interaction cannot cover this execution count budget with the fixed participant and Backend settings."))
                elif not function_count:
                    errors.append(_issue("$.deployment.functions.meterExecutionCount", "The Docker Function provider must explicitly enable execution counting for this budget."))
        instances = set()
        for ref in evaluation["instances"]:
            definition = fixed_definition(db, ref, ("TaskInstance", "TaskSuite"))
            instances.update([ref] if definition["kind"] == "TaskInstance" else definition["spec"]["instances"])
        for ref in instances:
            background = fixed_definition(db, ref, "TaskInstance")["spec"]["background"]
            path = "$.definitions." + ref + ".spec.background"
            if background["prepare"] or background["programs"]:
                errors.append(_issue(path, "Local interaction does not support Background preparation or programs."))
            for index, check in enumerate(background["checks"]):
                schedule = check.get("schedule", {})
                if schedule.get("on") or "every" in schedule or schedule.get("at_end"):
                    errors.append(_issue(f"{path}.checks[{index}].schedule",
                                         "Local interaction supports initial Background checks only."))
        selections = set()
        programs = 0
        for participant, ref in evaluation["participants"].items():
            definition = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
            settings = runtime["spec"]["participants"].get(participant, {})
            if definition["kind"] != "Candidate":
                errors.append(_issue("$.evaluation.spec.participants", "Local interaction requires direct Candidates, without Generators."))
                continue
            bindings = [binding for implementation in definition["spec"]["implementations"]
                        for binding in implementation["bindings"].values() if binding["kind"] == "program"]
            programs += len(bindings)
            if bindings:
                if set(settings) != {"candidate"}:
                    errors.append(_issue("$.runtime.spec.participants", "Each program participant must select only its Candidate Backend."))
                elif isinstance(settings["candidate"], str):
                    selections.add(settings["candidate"])
            elif settings:
                errors.append(_issue("$.runtime.spec.participants", "A value-only participant cannot select an unused local Backend."))
        if programs:
            if len(selections) != 1 or set(runtime["spec"]["backends"]) != selections:
                errors.append(_issue("$.runtime.spec.backends", "Local interaction ProgramBindings require exactly one shared Candidate Backend; extra or tool Backends are unsupported."))
            if not isinstance(deployment, dict) or deployment.get("candidate") is None:
                errors.append(_issue("$.deployment.candidate", "Local interaction ProgramBindings require a reviewed Candidate Docker deployment."))
            if evaluation["budget"]["limits"] and not candidate_count:
                errors.append(_issue("$.deployment.candidate.meterExecutionCount", "The Docker Candidate provider must explicitly enable execution counting for this budget."))
            if function_count and not evaluation["budget"]["limits"]:
                errors.append(_issue("$.deployment.functions.meterExecutionCount", "A local program deployment requires a supported execution count budget to enable metering."))
            if candidate_count and not function_count:
                errors.append(_issue("$.deployment.candidate.meterExecutionCount", "Candidate execution counting requires Function execution counting in the same deployment."))
        elif runtime["spec"]["backends"]:
            errors.append(_issue("$.runtime.spec.backends", "Value-only Candidates cannot select unused Backends."))
        elif isinstance(deployment, dict) and deployment.get("candidate") is not None:
            errors.append(_issue("$.deployment.candidate", "Value-only Candidates need no Candidate Docker deployment."))
    return errors


def _meter_enabled(deployment, provider):
    options = deployment.get(provider) if isinstance(deployment, dict) else None
    return isinstance(options, dict) and options.get("meterExecutionCount") is True


def _candidate_provider(store, runtime, deployment):
    from .candidate_runtime import CandidateDockerBackend
    from .local_evaluation import _directory

    selected_options = candidate_options(deployment)
    fixed = next(iter(runtime["spec"]["backends"].values()))
    options = fixed.get("config")
    required = {"state_dir", "resource_store", "image_id", "docker_command", *_CAPS.values()}
    optional = {"native_engine_reads", "meter_execution_count"}
    if (not isinstance(options, dict) or not required <= options.keys() or options.keys() - required - optional
            or fixed.get("credentials") != {}):
        raise ValueError("The fixed Candidate Backend must be the supported credential-free Docker deployment.")
    if ("native_engine_reads" in options) != ("native_engine_reads" in selected_options) or (
            "native_engine_reads" in options and options["native_engine_reads"] is not True):
        raise ValueError("The fixed Candidate Docker read mode differs from the reviewed deployment.")
    if ("meter_execution_count" in options) != ("meter_execution_count" in selected_options) or (
            "meter_execution_count" in options and options["meter_execution_count"] is not True):
        raise ValueError("The fixed Candidate Docker execution count mode differs from the reviewed deployment.")
    if not all(isinstance(options[key], str) and options[key] for key in ("state_dir", "resource_store", "docker_command")):
        raise ValueError("Candidate Backend paths and executable must be nonempty strings.")
    if Path(options["resource_store"]).resolve() != Path(store).resolve():
        raise ValueError("The fixed Candidate Backend belongs to another definition ledger.")
    path = Path(options["state_dir"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("The fixed Candidate Backend needs an absolute ordinary state directory.")
    command = shutil.which(options["docker_command"])
    if command is None or Path(command).resolve(strict=True) != Path(selected_options["docker_command"]).resolve(strict=True):
        raise ValueError("The fixed Candidate Docker executable differs from the operator's deployment.")
    if any(options[key] != value for key, value in selected_options.items() if key != "docker_command"):
        raise ValueError("The fixed Candidate image or caps differ from the reviewed deployment.")
    # binding() freezes source without initializing an authored journal path or
    # invoking the Backend adapter. Refuse arbitrary authored backend programs.
    expected = object.__new__(CandidateDockerBackend)
    expected.config = dict(options)
    from .candidate_runtime import _candidate_backend_binding_matches

    if not _candidate_backend_binding_matches(expected.binding(store), fixed):
        raise ValueError("The fixed Candidate Backend differs from this exact Core Docker implementation.")
    _directory(path, create=True)
    candidate = CandidateDockerBackend(options["state_dir"], **{key: value for key, value in options.items() if key != "state_dir"})
    candidate_binding = candidate.binding(store)
    if not _candidate_backend_binding_matches(candidate_binding, fixed):
        raise ValueError("The Candidate Backend configuration cannot be honored exactly.")
    return candidate, candidate_binding, selected_options


def providers(store, directory, evaluation_ref, runtime, environment, deployment):
    """Reconstruct the exact approved builtin providers, before native effects."""
    from .callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host
    from .docker_execution_backend import DockerExecutionBackend
    from .local_evaluation import _directory, _docker_options, _versions
    from .procedure_runtime import LocalProcedureBackend
    from .sdk.protocol import _validator

    required = {"initializationSchema", "functions"}
    if not isinstance(deployment, dict) or not required <= deployment.keys() or deployment.keys() - required - {"candidate", "generator"}:
        raise ValueError("Local interaction deployment requires initializationSchema and functions, with candidate or generator for its fixed participants.")
    initial = _validator(deployment["initializationSchema"]).schema
    function_options = _docker_options(deployment["functions"], allow_native_engine_reads=True, allow_execution_count=True)
    _, evaluation, environment_ref, _ = _versions(store, evaluation_ref, environment)
    errors = support_errors(store, evaluation_ref, runtime, environment, deployment)
    if errors:
        raise ValueError(errors[0]["message"])
    if deployment.get("candidate") is None:
        candidate, candidate_binding, selected_options = None, None, None
    else:
        candidate, candidate_binding, selected_options = _candidate_provider(store, runtime, deployment["candidate"])
    root = _directory(directory / "providers", create=True)
    native_engine_reads = function_options.pop("native_engine_reads", False)
    functions = DockerExecutionBackend(_directory(root / "functions", create=True), resource_store=store,
                                      enable_score_inputs=True, native_engine_reads=native_engine_reads, **function_options)
    function_binding = functions.binding(store)
    function_binding["adapter"]["command"][0] = os.path.abspath(function_binding["adapter"]["command"][0])
    procedure = LocalProcedureBackend(_directory(root / "procedure", create=True), resource_store=store)
    host = resolve_callback_host(store, environment_ref, deployment={"environment_version": environment_ref},
                                 initialization_schema=initial)
    validator = object.__new__(CallbackAdapterHost)
    validator.store, validator.environment_version, validator.resolution = store, environment_ref, host
    CallbackAdapterHost._validate_resolution(validator, host["configuration"], host["interpreter"]["path"])
    executables = {}
    for label, options in (("candidate", selected_options), ("functions", function_options)):
        if options is None:
            continue
        executable = Path(options["docker_command"]).resolve(strict=True)
        executables[label] = {"path": str(executable), "sha256": hashlib.sha256(executable.read_bytes()).hexdigest()}
    bindings = {"candidate": candidate_binding, "functions": function_binding, "procedure": procedure.binding(store),
                "descriptions": {"candidate": None if candidate is None else candidate.describe(),
                                 "functions": functions.describe(), "procedure": procedure.describe()},
                "adapter_host": host, "docker_executables": executables}
    if "generator" in deployment:
        from ._local_generator import resolve_generator

        generator = resolve_generator(store, runtime, deployment)
        bindings["generator"] = generator.binding(store)
        bindings["descriptions"]["generator"] = generator.describe()
        executable = Path(generator.config["docker_command"]).resolve(strict=True)
        executables["generator"] = {"path": str(executable), "sha256": hashlib.sha256(executable.read_bytes()).hexdigest()}
    return bindings, (candidate, functions, procedure), evaluation


def candidate_readiness(store, evaluation, candidate, *, count_limits=()):
    """Check actual fixed ProgramBindings with the real SDK, without submit."""
    from .candidate_runtime import freeze_candidate_sdk
    from .local_evaluation import _issue

    errors = []
    if candidate is None:
        return errors
    sdk = freeze_candidate_sdk(store)
    with read_database(store) as db:
        for participant, ref in evaluation["spec"]["participants"].items():
            definition = fixed_definition(db, ref, "Candidate")["spec"]
            for implementation in definition["implementations"]:
                for name, binding in implementation["bindings"].items():
                    if binding["kind"] != "program":
                        continue
                    identity = "review:" + request_digest([participant, ref, implementation["task"], name])
                    probe = {"program": binding["program"], "sdk": sdk, "resources": [], "start": {
                        "message_id": "program-started:" + identity, "sequence": 1,
                        "payload": {"type": "program_started", "program_run_id": identity,
                                    "role": "candidate", "options": binding["options"]}}}
                    if not candidate.prepare(probe, [])["ready"]:
                        errors.append(_issue("$.definitions." + ref, "Candidate program, SDK, fixed Docker image or isolated channel is unavailable."))
                    elif count_limits and not candidate.prepare(probe, list(count_limits))["ready"]:
                        errors.append(_issue("$.deployment.candidate", "The fixed Docker Candidate provider rejected execution-count preparation."))
    return errors


def launch_host_resolution(reviewed, run_id):
    """Add only the allocated identity to the already-reviewed host bytes."""
    result = deepcopy(reviewed)
    if result["configuration"] != {"environment_version": result["environment_version"]}:
        raise ValueError("Reviewed Callback host configuration is not the local deployment template.")
    result["configuration"]["run_id"] = run_id
    # Explicit canonicalization rejects values which cannot be persisted.
    canonical_json_bytes(result)
    return result
