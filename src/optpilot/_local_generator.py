"""Exact, single-provider Generator deployment for local Callback Evaluations.

Static checks read fixed declarations and current builtin bytes only. Readiness
may inspect Docker but never submits authored work. RuntimeSettings and their
provider state directory are never rewritten by the local controller.
"""

from pathlib import Path
import hashlib
import sys

from ._backend_source import backend_source_snapshot
from ._content_identity import canonical_json_bytes, request_digest
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database
from .definition_resources import directory_ref


def _issue(path, message):
    return {"path": path, "message": str(message), "schema_path": ""}


def has_generators(db, evaluation):
    return any(fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))["kind"] == "CandidateGenerator"
               for ref in evaluation["participants"].values())


def _fixed_options(fixed):
    from ._local_interaction import _CAPS, candidate_options

    options = fixed["config"]
    required = {"state_dir", "resource_store", "image_id", "docker_command", *_CAPS.values()}
    if (not isinstance(options, dict) or not required <= options.keys()
            or options.keys() - required - {"native_engine_reads"} or fixed["credentials"] != {}):
        raise ValueError("Generator requires one credential-free builtin Docker provider without execution counting.")
    if "native_engine_reads" in options and options["native_engine_reads"] is not True:
        raise ValueError("Fixed Generator native_engine_reads must be absent or true.")
    for key in ("state_dir", "resource_store", "docker_command"):
        if not isinstance(options[key], str) or not options[key] or not Path(options[key]).is_absolute():
            raise ValueError("Generator paths and Docker executable must be fixed absolute paths.")
    if Path(options["state_dir"]).is_symlink() or any(char in options["state_dir"] for char in (",", "\r", "\n")):
        raise ValueError("Generator state directory must be an ordinary path without commas or newlines.")
    raw = {"imageId": options["image_id"], "dockerCommand": options["docker_command"],
           **{source: options[target] for source, target in _CAPS.items()},
           **({"nativeEngineReads": True} if options.get("native_engine_reads") else {})}
    parsed = candidate_options(raw)
    if any(options[key] != value for key, value in parsed.items()):
        raise ValueError("Generator fixed Docker configuration is not canonical.")
    return options


def _exact_builtin(fixed):
    """Compute current source identity without freezing it into the ledger."""
    options = _fixed_options(fixed)
    manifest, _ = backend_source_snapshot(Path(__file__).parent, include_file_symlinks=False)
    expected = {"adapter": {"source": {"class": "Directory", "ref": directory_ref(canonical_json_bytes(manifest))},
                "command": [str(Path(sys.executable).resolve(strict=True)), "-m", "optpilot.candidate_runtime"],
                "options_schema": {"type": "null"}}, "config": options, "credentials": {}}
    if fixed != expected:
        raise ValueError("Generator Backend must match this exact builtin Docker source and Python executable.")


def static_errors(db, evaluation, runtime, environment):
    """Return the local Generator scope errors in the caller's read snapshot."""
    errors = []

    def reject(path, message):
        errors.append(_issue(path, message))

    names = evaluation["environments"]
    selected = environment if environment is not None else next(iter(names)) if len(names) == 1 else None
    if not isinstance(selected, str) or selected not in names:
        reject("$.evaluation.spec.environments", "Local Generator requires one explicitly selected create Callback Environment.")
    else:
        definition = fixed_definition(db, names[selected], "Environment")["spec"]
        if definition["mode"] != "create" or definition["backends"]:
            reject("$.evaluation.spec.environments", "Local Generator requires independent create Callback without Backend bindings.")
    selections = set()
    for name, ref in evaluation["participants"].items():
        definition = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
        settings = runtime["spec"]["participants"].get(name, {})
        if definition["kind"] == "CandidateGenerator":
            if set(settings) != {"generator"} or not isinstance(settings.get("generator"), str):
                reject("$.runtime.spec.participants", "Each local Generator must select only its Generator Backend.")
            else:
                selections.add(settings["generator"])
        else:
            if settings or any(binding["kind"] != "value" for implementation in definition["spec"]["implementations"]
                               for binding in implementation["bindings"].values()):
                reject("$.evaluation.spec.participants", "Direct participants alongside local Generators require value-only Candidates without Backend selections.")
    if len(selections) != 1 or set(runtime["spec"]["backends"]) != selections:
        reject("$.runtime.spec.backends", "Local Generators require exactly one shared builtin provider and no extra or tool Backends.")
    else:
        try:
            _exact_builtin(runtime["spec"]["backends"][next(iter(selections))])
        except (OSError, ValueError, KeyError, TypeError) as error:
            reject("$.runtime.spec.backends", str(error))
    for index, limit in enumerate(evaluation["budget"]["limits"]):
        if limit["meter"] != "trial_count":
            reject(f"$.evaluation.spec.budget.limits[{index}]", "Local Generators support only trial_count budgets.")
    members = set()
    for ref in evaluation["instances"]:
        definition = fixed_definition(db, ref, ("TaskInstance", "TaskSuite"))
        members.update([ref] if definition["kind"] == "TaskInstance" else definition["spec"]["instances"])
    for ref in members:
        background = fixed_definition(db, ref, "TaskInstance")["spec"]["background"]
        if background["prepare"] or background["programs"] or background["checks"]:
            reject("$.definitions." + ref + ".spec.background", "Local Generator evaluations do not support Background work or checks.")
    return errors


def deployment_errors(deployment):
    errors = []
    if not isinstance(deployment, dict) or not isinstance(deployment.get("generator"), dict):
        errors.append(_issue("$.deployment.generator", "Local Generators require a reviewed Generator Docker deployment."))
    if isinstance(deployment, dict):
        if "candidate" in deployment:
            errors.append(_issue("$.deployment.candidate", "Local Generator evaluations execute only value Candidates; omit Candidate deployment."))
        generator = deployment.get("generator")
        if isinstance(generator, dict) and "meterExecutionCount" in generator:
            errors.append(_issue("$.deployment.generator.meterExecutionCount", "Generator deployment does not support meterExecutionCount."))
        functions = deployment.get("functions")
        if isinstance(functions, dict) and functions.get("meterExecutionCount") is True:
            errors.append(_issue("$.deployment.functions.meterExecutionCount", "Generator trial_count does not enable Function execution counting."))
    return errors


def resolve_generator(store, runtime, deployment, *, expected=None):
    """Reconstruct the original provider and optionally verify reviewed identity.

    This separate resolver preserves the existing three-provider local tuple.
    Every caller repeats exact fixed-binding checks before using the provider.
    """
    from ._local_interaction import candidate_options
    from .candidate_runtime import CandidateDockerBackend
    from .local_evaluation import _directory

    raw = deployment.get("generator")
    if raw is None:
        if expected is not None and "generator" in expected:
            raise ValueError("Original Generator deployment is missing.")
        return None
    errors = deployment_errors(deployment)
    if errors:
        raise ValueError(errors[0]["message"])
    fixed, = runtime["spec"]["backends"].values()
    _exact_builtin(fixed)
    options = fixed["config"]
    if Path(options["resource_store"]).resolve() != Path(store).resolve():
        raise ValueError("The fixed Generator Backend belongs to another definition ledger.")
    selected = candidate_options(raw)
    if (any(options.get(key) != value for key, value in selected.items())
            or ("native_engine_reads" in options) != ("native_engine_reads" in selected)):
        raise ValueError("The fixed Generator image, Docker executable or caps differ from the reviewed deployment.")
    _directory(options["state_dir"], create=True)
    provider = CandidateDockerBackend(options["state_dir"], **{key: value for key, value in options.items() if key != "state_dir"})
    binding = provider.binding(store)
    if binding != fixed:
        raise ValueError("The fixed Generator Backend configuration cannot be honored exactly.")
    if expected is not None and (binding != expected.get("generator")
            or provider.describe() != expected["descriptions"].get("generator")):
        raise ValueError("Generator provider differs from the reviewed exact deployment.")
    if expected is not None:
        executable = Path(options["docker_command"]).resolve(strict=True)
        identity = {"path": str(executable), "sha256": hashlib.sha256(executable.read_bytes()).hexdigest()}
        if identity != expected["docker_executables"].get("generator"):
            raise ValueError("Generator Docker executable differs from the reviewed exact deployment.")
    return provider


def generator_readiness(store, evaluation, provider):
    """Prepare original Generator program/options, SDK and trial grants; never submit."""
    from .candidate_runtime import freeze_generator_sdk

    if provider is None:
        return []
    errors, probes = [], []
    sdk = freeze_generator_sdk(store)
    with read_database(store) as db:
        for participant, ref in evaluation["spec"]["participants"].items():
            definition = fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))
            if definition["kind"] != "CandidateGenerator":
                continue
            identity = "review:" + request_digest([participant, ref])
            generator = definition["spec"]
            probes.append((ref, {"program": generator["program"], "sdk": sdk, "resources": [], "start": {
                "message_id": "program-started:" + identity, "sequence": 1, "payload": {
                    "type": "program_started", "program_run_id": identity, "role": "generator",
                    "options": generator["options"], "instances": evaluation["spec"]["trials"].get(participant, {}).get("instances", [])}}}))
    for ref, probe in probes:
        if not provider.prepare(probe, [])["ready"]:
            errors.append(_issue("$.definitions." + ref, "Generator program, SDK, fixed Docker image or isolated channel is unavailable."))
    return errors
