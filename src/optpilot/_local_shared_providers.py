"""Exact builtin provider review for the bounded shared local deployment.

Review may freeze resources and inspect native readiness. It never submits work,
allocates a run, constructs a Callback host or mutates authored RuntimeSettings.
Only the future group driver may execute the providers reconstructed here.
"""

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import re

from . import local_evaluation as local
from . import _local_shared_registration as storage
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database
from ._local_interaction import _candidate_provider, candidate_options, candidate_readiness
from ._local_shared_support import validate_shared_member


REVIEW_FORMAT = "optpilot.local-shared-provider-review.v1"
_INPUTS = ("store", "role", "run_id", "evaluation_ref", "runtime", "environment", "group_state_dir",
           "provider_state_dir", "deployment", "owner_host_binding", "system_binding")
_REVIEW_FIELDS = ("format", "inputs", "validation", "support", "readiness", "ready", "providers",
                  "descriptions", "docker_executables", "host_binding", "system_binding", "review_id")


def _overlap(left, right):
    return left == right or left in right.parents or right in left.parents


def _identity(review):
    return storage.digest("shared-provider-review", {key: value for key, value in review.items() if key != "review_id"})


def validate_review(review):
    """Validate saved bounded review bytes without contacting providers."""
    storage.shape(review, _REVIEW_FIELDS, "shared provider review")
    storage.shape(review["inputs"], _INPUTS, "shared provider review inputs")
    if (review["format"] != REVIEW_FORMAT or review["ready"] is not True
            or review["review_id"] != _identity(review)):
        raise ValueError("Shared provider review is not a complete fixed successful review.")
    for name in ("validation", "support", "readiness"):
        if not storage.same(review[name], {"valid": True, "errors": []}):
            raise ValueError("Shared provider review contains unresolved checks.")
    storage.shape(review["providers"], ("candidate", "functions", "procedure"), "review provider bindings")
    storage.shape(review["descriptions"], ("candidate", "functions", "procedure"), "review provider descriptions")
    if not isinstance(review["docker_executables"], dict):
        raise ValueError("Malformed reviewed Docker executable identities.")
    required = {"functions"} | ({"candidate"} if review["providers"]["candidate"] is not None else set())
    if set(review["docker_executables"]) != required:
        raise ValueError("Docker identities do not cover the fixed providers.")
    for value in review["docker_executables"].values():
        storage.shape(value, ("path", "sha256"), "reviewed executable")
        if (not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
                or not isinstance(value["path"], str) or not Path(value["path"]).is_absolute()):
            raise ValueError("Invalid reviewed executable digest.")
    return review


def _peer_group(inputs, *, recovering=False):
    from .local_shared_evaluation import _read_group, _committed_group, _peer_join_allowed

    directory = Path(inputs["group_state_dir"])
    group_file = local._read_json(directory / "group.json")
    if not isinstance(group_file, dict):
        raise ValueError("Peer review requires the original committed owner registration.")
    store, directory, registry = storage.scope(inputs["store"], directory, group_file.get("group_id"))
    group = _read_group(store, directory, registry, group_file["group_id"])
    _committed_group(group, directory)
    if not storage.same(group["host_binding"], inputs["owner_host_binding"]):
        raise ValueError("Peer review cannot replace the original owner host binding.")
    if not recovering:
        _peer_join_allowed(group, directory)
    old_root = Path(group["owner"]["review"]["inputs"]["provider_state_dir"])
    if _overlap(old_root, Path(inputs["provider_state_dir"])):
        raise ValueError("Owner and peer require separate Function and Procedure state directories.")
    return group


def _peer_context(inputs, peer, *, recovering=False):
    """Validate caller selections against original registered Core evidence."""
    group = _peer_group(inputs, recovering=recovering)
    # Peer input has no review until this function completes. System evidence
    # checks intentionally use only fixed member identity and provider bindings.
    system = storage.confirmed_system(group, peer, require_open=not recovering, unreviewed_peer=True)
    if not storage.same(system, inputs["system_binding"]):
        raise ValueError("Peer review system selection differs from the original confirmed open.")
    if recovering:
        with read_database(inputs["store"]) as db:
            row = db.execute("SELECT c.termination_confirmed_at,r.sealed_at FROM evaluation_connections c "
                "JOIN evaluation_runs r ON r.id=c.evaluation_run_id WHERE c.connection_id=?",
                (system["connection_id"],)).fetchone()
            if row is None or row["termination_confirmed_at"] is not None or row["sealed_at"] is not None:
                raise ValueError("An active peer cannot recover a terminated or sealed owner system.")
    return deepcopy(group["host_binding"]), system


def _resolve(inputs, *, recovering=False):
    from .callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host
    from .docker_execution_backend import DockerExecutionBackend
    from .procedure_runtime import LocalProcedureBackend
    from .sdk.protocol import _validator

    store = storage.path(inputs["store"])
    directory = storage.path(inputs["group_state_dir"])
    root = storage.path(inputs["provider_state_dir"])
    if _overlap(directory, root) or _overlap(store, root):
        raise ValueError("Provider state must be separate from the group directory and definition ledger.")
    if inputs["role"] == "peer":
        _peer_group(inputs, recovering=recovering)
    elif inputs["owner_host_binding"] is not None or inputs["system_binding"] is not None:
        raise ValueError("Owner review cannot adopt another host or system.")
    deployment = inputs["deployment"]
    if (not isinstance(deployment, dict) or not {"initializationSchema", "functions"} <= deployment.keys()
            or deployment.keys() - {"initializationSchema", "functions", "candidate"}):
        raise ValueError("Shared deployment requires initializationSchema and functions, with optional candidate.")
    initial = _validator(deployment["initializationSchema"]).schema
    options = local._docker_options(deployment["functions"], allow_native_engine_reads=True)
    runtime = inputs["runtime"]
    with read_database(store) as db:
        evaluation = fixed_definition(db, inputs["evaluation_ref"], "Evaluation")
        environment_ref = evaluation["spec"]["environments"][inputs["environment"]]
        environment = fixed_definition(db, environment_ref, "Environment")["spec"]
    has_candidate = bool(runtime["spec"]["backends"])
    if has_candidate != (deployment.get("candidate") is not None):
        raise ValueError("Shared Candidate deployment must match the fixed program participants.")
    candidate = candidate_binding = candidate_config = None
    if has_candidate:
        if "meterExecutionCount" in deployment["candidate"]:
            raise ValueError("Shared deployment does not enable Candidate execution counting.")
        candidate_config = candidate_options(deployment["candidate"])
        fixed = next(iter(runtime["spec"]["backends"].values()))
        candidate_path = storage.path(fixed["config"]["state_dir"])
        if _overlap(candidate_path, directory) or _overlap(candidate_path, root) or _overlap(candidate_path, store):
            raise ValueError("Candidate state must remain separate from group, Function, Procedure and ledger state.")
        candidate, candidate_binding, candidate_config = _candidate_provider(store, runtime, deployment["candidate"])
        # The shared profile requires the exact authored binding, not aliases
        # which Python's scalar equality could silently equate.
        if not storage.same(candidate_binding, fixed):
            raise ValueError("Shared Candidate provider differs from the exact authored RuntimeSettings.")
    local._directory(root, create=True)
    native_reads = options.pop("native_engine_reads", False)
    functions = DockerExecutionBackend(local._directory(root / "functions", create=True), resource_store=store,
        enable_score_inputs=True, native_engine_reads=native_reads, **options)
    function_binding = functions.binding(store)
    function_binding["adapter"]["command"][0] = os.path.abspath(function_binding["adapter"]["command"][0])
    procedure = LocalProcedureBackend(local._directory(root / "procedure", create=True), resource_store=store)
    bindings = {"candidate": candidate_binding, "functions": function_binding, "procedure": procedure.binding(store)}
    descriptions = {"candidate": None if candidate is None else candidate.describe(),
        "functions": functions.describe(), "procedure": procedure.describe()}
    member = {"run_id": inputs["run_id"], "evaluation_ref": inputs["evaluation_ref"], "runtime": runtime,
        "environment": inputs["environment"], "state_dir": str(directory / "members" / inputs["role"]),
        "providers": bindings}
    if inputs["role"] == "owner":
        if inputs["owner_host_binding"] is not None or inputs["system_binding"] is not None:
            raise ValueError("Owner review cannot adopt another host or system.")
        host = resolve_callback_host(store, environment_ref,
            deployment={"run_id": inputs["run_id"], "environment_version": environment_ref}, initialization_schema=initial)
        validator = object.__new__(CallbackAdapterHost)
        validator.store, validator.environment_version, validator.resolution = store, environment_ref, host
        validator._validate_resolution(host["configuration"], host["interpreter"]["path"])
        host = {"state_dir": str(directory / "members/owner/controller-state/adapter"),
            "coordinator_id": "coordinator:" + inputs["run_id"], "resolution": host}
        system = None
    else:
        host, system = _peer_context(inputs, member, recovering=recovering)
        if not storage.same(initial, host["resolution"]["initialization_schema"]):
            raise ValueError("Peer initialization schema differs from the original host.")
        if not storage.same(environment["implementation"], host["resolution"]["program"]):
            raise ValueError("Peer implementation differs from the fixed owner host.")
    executables = {}
    for name, config in (("functions", options), ("candidate", candidate_config)):
        if config is not None:
            executable = Path(config["docker_command"]).resolve(strict=True)
            executables[name] = {"path": str(executable), "sha256": hashlib.sha256(executable.read_bytes()).hexdigest()}
    return {"providers": bindings, "descriptions": descriptions, "host_binding": host,
            "system_binding": system, "docker_executables": executables}, (candidate, functions, procedure), evaluation


def _inspect(inputs, *, recovering=False):
    checked = validate_shared_member(inputs["store"], inputs["evaluation_ref"], inputs["runtime"],
                                    role=inputs["role"], environment=inputs["environment"])
    inputs = {**inputs, "environment": checked["environment"]}
    result = {"format": REVIEW_FORMAT, "inputs": inputs, "validation": checked["validation"], "support": checked["support"],
        "readiness": None, "ready": False, "providers": None, "descriptions": None, "docker_executables": None,
        "host_binding": None, "system_binding": None, "review_id": None}
    if not checked["supported"]:
        return result, None
    errors = []
    providers = None
    try:
        resolved, providers, evaluation = _resolve(inputs, recovering=recovering)
        result.update(resolved)
        candidate, functions, procedure = providers
        source = evaluation["spec"]["procedure"]["source"]
        probe = {"source": source, "command": ["python", "-c", "pass"], "stdin": None, "resources": []}
        if not functions.prepare(probe, [])["ready"]:
            errors.append(local._issue("$.deployment.functions", "Fixed Docker Function image or runtime is unavailable."))
        errors.extend(candidate_readiness(inputs["store"], evaluation, candidate))
        request = {"program": evaluation["spec"]["procedure"], "start": {"type": "program_started", "program_run_id": "review",
            "role": "procedure", "options": evaluation["spec"]["procedure_options"], "evaluation": evaluation["spec"]}, "services": {}}
        if not procedure.prepare(request, [])["ready"]:
            errors.append(local._issue("$.evaluation.spec.procedure", "Fixed Procedure source or runtime is unavailable."))
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        errors.append(local._issue("$.deployment", error))
    result["readiness"] = local._validation(errors)
    result["ready"] = not errors
    if result["ready"]:
        result["review_id"] = _identity(result)
    return local._json(result), providers


def _inputs(store, *, role, run_id, evaluation_ref, runtime, environment, group_state_dir, provider_state_dir,
            deployment, owner_host_binding=None, system_binding=None):
    local._posix()
    local._text(run_id, "run_id")
    for suffix in ("", "-journal", "-wal", "-shm"):
        storage.path(Path(store) / ("experiments.sqlite3" + suffix))
    return local._json({"store": str(storage.path(store)), "role": role, "run_id": run_id, "evaluation_ref": evaluation_ref,
        "runtime": runtime, "environment": environment, "group_state_dir": str(storage.path(group_state_dir)),
        "provider_state_dir": str(storage.path(provider_state_dir)), "deployment": deployment,
        "owner_host_binding": owner_host_binding, "system_binding": system_binding})


def inspect_shared_member_deployment(store, **arguments):
    """Review exact sources, providers and native readiness without executing work.

    ``provider_state_dir`` must be an independent directory outside both the
    ledger and group state trees. A peer requires its own independent provider
    tree. Candidate state remains the exact authored RuntimeSettings path.
    """
    return _inspect(_inputs(store, **arguments))[0]


def resolve_shared_member_deployment(store, *, expected_review_id, **arguments):
    """Reconstruct only the exact successful review; return no host or execution."""
    review, providers = _inspect(_inputs(store, **arguments))
    if not review["ready"] or review["review_id"] != expected_review_id:
        raise ValueError("Shared member deployment differs from its original successful review.")
    validate_review(review)
    return review, providers


def resolve_registered_shared_member(group, intent):
    """Internal driver convenience: resolve only the member's saved review inputs."""
    from .local_shared_evaluation import _read_group, _committed_group, _member_state

    review = validate_review(intent["member"]["review"])
    arguments = deepcopy(review["inputs"])
    store = arguments.pop("store")
    if store != group["store"] or review["inputs"]["role"] != intent["role"]:
        raise ValueError("Reviewed member belongs to another group scope.")
    store, directory, registry = storage.scope(store, group["state_dir"], group["group_id"])
    original = _read_group(store, directory, registry, group["group_id"])
    if not storage.same(group, original):
        raise ValueError("Shared recovery cannot replace the registered group.")
    _committed_group(original, directory)
    _member_state(original, directory, intent["role"], required=True)
    if not storage.same(local._read_json(directory / (intent["role"] + ".json")), intent):
        raise ValueError("Shared recovery cannot replace the committed member.")
    current, providers = _inspect(_inputs(store, **arguments), recovering=True)
    if not current["ready"] or current["review_id"] != review["review_id"]:
        raise ValueError("Shared recovery providers differ from the original successful review.")
    validate_review(current)
    return current, providers
