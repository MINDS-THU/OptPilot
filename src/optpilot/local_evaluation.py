"""Explicit trusted local deployment and durable control of bounded Evaluations.

Review may freeze Core resources and inspect Docker, but never runs authored
Adapter or procedure code. Preparation saves original inputs before allocation;
resume is the only operation that drives authored work. This same-user POSIX
controller is deliberately narrower than the definition language.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Callable

try:
    import fcntl
except ImportError:  # Importing Core remains possible on unsupported platforms.
    fcntl = None

from ._content_identity import canonical_json_bytes
from ._evaluation_executions import read_execution
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database
from .evaluation_ledger import allocate_evaluation, reject_evaluation
from .evaluation_preflight import preflight_evaluation

_MAX_JSON = 512 * 1024
_MAX_ERROR = 4096
_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_FORMAT = "optpilot.local-evaluation.v1"
_RUN_FIELDS = ("allocated_at", "admitted_at", "launch_rejected_at", "activity_ended_at", "sealed_at",
               "procedure_run_id", "report_revision")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _json(value):
    raw = canonical_json_bytes(value)
    if len(raw) > _MAX_JSON:
        raise ValueError("Local Evaluation inputs exceed 512 KiB.")
    return json.loads(raw)


def _text(value, label, maximum=512):
    if not isinstance(value, str) or not value or "\0" in value or len(value.encode()) > maximum:
        raise ValueError(f"{label} must contain 1..{maximum} UTF-8 bytes without NUL.")
    return value


def _directory(path, *, create=False):
    value = Path(path).expanduser()
    if not value.is_absolute() or value.is_symlink():
        raise ValueError("Local Evaluation state requires an absolute ordinary directory.")
    if create:
        value.mkdir(parents=True, exist_ok=True, mode=0o700)
    resolved = value.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Local Evaluation state must be a directory owned by this user.")
    return resolved


def _read_json(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > _MAX_JSON:
            raise ValueError("Local Evaluation state must be a bounded ordinary file owned by this user.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_JSON + 1)
    finally:
        os.close(descriptor)
    value = json.loads(raw)
    if len(raw) > _MAX_JSON or not isinstance(value, dict) or canonical_json_bytes(value) != raw:
        raise ValueError("Local Evaluation state is malformed or noncanonical.")
    return value


def _write_json(directory, name, value, *, exclusive=False):
    path = directory / name
    if path.is_symlink():
        raise ValueError("Local Evaluation state cannot contain symbolic links.")
    data = canonical_json_bytes(_json(value))
    descriptor, temporary = tempfile.mkstemp(prefix="." + name + ".", dir=directory)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # A crash can leave an unused temporary file, never a partial manifest.
        if exclusive:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _posix():
    if fcntl is None or os.name != "posix":
        raise NotImplementedError("The local Evaluation controller requires POSIX advisory locks.")


@contextmanager
def _controller_lock(directory):
    _posix()
    descriptor = os.open(directory / ".controller.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Controller lock must be an ordinary file.")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("This Evaluation controller is already active.") from error
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _active(directory):
    _posix()
    try:
        descriptor = os.open(directory / ".controller.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
    finally:
        os.close(descriptor)


def _issue(path, message):
    return {"path": path, "message": str(message)[:_MAX_ERROR], "schema_path": ""}


def _validation(errors):
    visible = errors[:99] if len(errors) > 100 else errors
    bounded = [{key: issue[key][:1024] for key in ("path", "message", "schema_path")} for issue in visible]
    if len(errors) > 100:
        bounded.append(_issue("$", "Additional validation issues were omitted."))
    return {"valid": not errors, "errors": bounded}


def _docker_options(raw, *, allow_native_engine_reads=False, allow_execution_count=False):
    supported = {"imageId", "dockerCommand", "timeoutSeconds", "maxOutputBytes"}
    if allow_native_engine_reads:
        supported.add("nativeEngineReads")
    if allow_execution_count:
        supported.add("meterExecutionCount")
    if not isinstance(raw, dict) or set(raw) - supported:
        raise ValueError("Functions deployment contains unsupported fields.")
    image, timeout, maximum = raw.get("imageId"), raw.get("timeoutSeconds"), raw.get("maxOutputBytes")
    if not isinstance(image, str) or len(image) != 71 or not image.startswith("sha256:") or any(
            char not in "0123456789abcdef" for char in image[7:]):
        raise ValueError("Functions imageId must be an immutable sha256 image reference.")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 3600:
        raise ValueError("Functions timeoutSeconds must be greater than 0 and at most 3600.")
    if type(maximum) is not int or not 256 <= maximum <= 262144:
        raise ValueError("Functions maxOutputBytes must be an integer between 256 and 262144.")
    command = raw.get("dockerCommand", "docker")
    if not isinstance(command, str) or not command or any(char in command for char in ("\0", "\n", "\r")):
        raise ValueError("Functions dockerCommand must name one executable.")
    executable = shutil.which(command)
    if executable is None:
        raise ValueError("The selected Docker executable is unavailable.")
    result = {"image_id": image, "docker_command": str(Path(executable).absolute()),
              "timeout_seconds": timeout, "max_output_bytes": maximum}
    if allow_native_engine_reads and "nativeEngineReads" in raw:
        if type(raw["nativeEngineReads"]) is not bool:
            raise ValueError("Functions nativeEngineReads must be a boolean.")
        if raw["nativeEngineReads"]:
            result["native_engine_reads"] = True
    if allow_execution_count and "meterExecutionCount" in raw:
        if type(raw["meterExecutionCount"]) is not bool:
            raise ValueError("Functions meterExecutionCount must be a boolean.")
        if raw["meterExecutionCount"]:
            result["meter_execution_count"] = True
    return result


def _versions(store, evaluation_ref, environment):
    with read_database(store) as db:
        evaluation = fixed_definition(db, evaluation_ref, "Evaluation")
        environments = evaluation["spec"]["environments"]
        if environment is None:
            if len(environments) != 1:
                raise ValueError("Select one declared Environment for this local deployment.")
            environment = next(iter(environments))
        if not isinstance(environment, str) or environment not in environments:
            raise ValueError("Selected Environment is not part of the fixed Evaluation.")
        ref = environments[environment]
        return environment, evaluation, ref, fixed_definition(db, ref, "Environment")


def _providers(store, directory, evaluation_ref, environment, deployment):
    """Resolve approved builtin providers without launching authored programs."""
    from .batch_adapter_runtime import BatchAdapterHost, resolve_batch_host
    from .docker_execution_backend import DockerExecutionBackend
    from .procedure_runtime import LocalProcedureBackend
    from .sdk.protocol import _validator

    if not isinstance(deployment, dict) or set(deployment) != {"initializationSchema", "functions"}:
        raise ValueError("Local batch deployment requires only initializationSchema and functions.")
    initial = _validator(deployment["initializationSchema"]).schema
    function_options = _docker_options(deployment["functions"], allow_execution_count=True)
    environment, evaluation, environment_ref, environment_doc = _versions(store, evaluation_ref, environment)
    spec = environment_doc["spec"]
    config = spec["config"]
    if spec["mode"] != "create" or not isinstance(config, dict) or config.get("backend") not in spec["backends"]:
        raise ValueError("Local batch requires a create-mode Environment with an explicit Docker Backend.")
    fixed = spec["backends"][config["backend"]]
    options = fixed.get("config")
    required = {"state_dir", "resource_store", "image_id", "docker_command", "timeout_seconds", "max_output_bytes"}
    if not isinstance(options, dict) or not required <= options.keys() or set(options) - required - {"meter_execution_count"}:
        raise ValueError("The fixed Environment Backend is not a supported Docker deployment.")
    if Path(options["resource_store"]).resolve() != Path(store).resolve():
        raise ValueError("The fixed Environment Backend belongs to another definition ledger.")
    if not Path(options["state_dir"]).is_absolute() or Path(options["state_dir"]).is_symlink():
        raise ValueError("The fixed Environment Backend needs an absolute ordinary state directory.")
    # An authored Docker command is never executed merely because it is in a
    # definition: it must be the executable explicitly selected by the operator.
    selected_command = Path(function_options["docker_command"]).resolve(strict=True)
    fixed_command = shutil.which(options["docker_command"])
    if fixed_command is None or Path(fixed_command).resolve(strict=True) != selected_command:
        raise ValueError("The fixed Environment Docker executable differs from the operator's deployment.")
    # binding() only freezes source and uses config; compare before creating the
    # author's declared journal directory or contacting its Docker endpoint.
    expected = object.__new__(DockerExecutionBackend)
    expected.config = dict(options)
    if expected.binding(store) != fixed:
        raise ValueError("The fixed Environment Backend differs from this exact Core Docker implementation.")
    simulation = DockerExecutionBackend(options["state_dir"], resource_store=options["resource_store"],
        image_id=options["image_id"], docker_command=options["docker_command"],
        timeout_seconds=options["timeout_seconds"], max_output_bytes=options["max_output_bytes"],
        meter_execution_count=options.get("meter_execution_count", False))
    if simulation.binding(store) != fixed:
        raise ValueError("The Environment Backend configuration cannot be honored exactly.")
    providers_root = _directory(directory / "providers", create=True)
    functions = DockerExecutionBackend(_directory(providers_root / "functions", create=True), resource_store=store,
                                      enable_score_inputs=True, **function_options)
    procedure = LocalProcedureBackend(_directory(providers_root / "procedure", create=True), resource_store=store)
    host = resolve_batch_host(store, environment_ref, deployment={"environment_version": environment_ref},
                              initialization_schema=initial)
    # This method validates saved source, interpreter, flags and entrypoint; it
    # does not attach/start the host. Reuse its exact startup validation.
    validator = object.__new__(BatchAdapterHost)
    validator.store, validator.environment_version, validator.resolution = store, environment_ref, host
    BatchAdapterHost._validate_resolution(validator, host["configuration"], host["interpreter"]["path"])
    bindings = {"simulation": fixed, "functions": functions.binding(store), "procedure": procedure.binding(store),
                "descriptions": {"simulation": simulation.describe(), "functions": functions.describe(),
                                 "procedure": procedure.describe()},
                "adapter_host": host, "docker_executable": {"path": str(selected_command),
                    "sha256": hashlib.sha256(selected_command.read_bytes()).hexdigest()}}
    return bindings, (simulation, functions, procedure), evaluation


def _identity(store, directory, evaluation_ref, runtime, profile, environment, deployment, bindings):
    return "local-deployment:sha256:" + hashlib.sha256(canonical_json_bytes({
        "store": str(Path(store).resolve()), "state_dir": str(directory), "evaluation_ref": evaluation_ref,
        "runtime": runtime, "profile": profile, "environment": environment, "deployment": deployment,
        "bindings": bindings})).hexdigest()


def _deployment_providers(store, directory, evaluation_ref, runtime, profile, environment, deployment):
    if profile == "interaction":
        from ._local_interaction import providers

        return providers(store, directory, evaluation_ref, runtime, environment, deployment)
    return _providers(store, directory, evaluation_ref, environment, deployment)


def inspect_local_deployment(store, *, evaluation_ref, runtime, profile, environment=None, deployment, state_dir):
    """Review a bounded deployment without allocating or authored execution.

    ``ready`` combines definition validation, supported scope and current native
    readiness. The opaque deployment_id binds exact inputs, directory, provider
    identities and interpreter. It is required by prepare after explicit trust.
    Static checks are available without POSIX locks. Native readiness and
    preparation require them.
    """
    runtime, deployment = _json(runtime), _json(deployment)
    static = preflight_evaluation(store, evaluation_ref, runtime, profile=profile, environment=environment)
    support = static["support"]
    if support is not None:
        errors = list(support["errors"])
        if profile == "interaction" and not errors:
            from ._local_interaction import support_errors

            errors.extend(support_errors(store, evaluation_ref, runtime, environment, deployment))
        elif profile == "batch" and (runtime["spec"]["backends"] or any(runtime["spec"]["participants"].values())):
            errors.append(_issue("$.runtime.spec", "Local batch cannot honor RuntimeSettings Backend overrides."))
        if profile == "batch" and isinstance(deployment, dict) and isinstance(deployment.get("functions"), dict) \
                and deployment["functions"].get("meterExecutionCount") is True:
            from ._batch_support import joint_batch_count_scope

            with read_database(store) as db:
                evaluation = fixed_definition(db, evaluation_ref, "Evaluation")["spec"]
                if not joint_batch_count_scope(db, evaluation, runtime, environment):
                    errors.append(_issue("$.deployment.functions.meterExecutionCount",
                        "Joint batch execution counting requires one value-only Candidate, one create simulation Backend, "
                        "no RuntimeSettings Backend overrides or trials, and only nonempty docker_execution_count limits."))
        support = _validation(errors)
    result = {"validation": _validation(static["validation"]["errors"]), "support": support, "readiness": None, "ready": False,
              "environment": environment, "deployment": deployment, "deployment_id": None}
    if not static["validation"]["valid"] or support is None or not support["valid"]:
        return result
    try:
        _posix()
    except NotImplementedError as error:
        result["readiness"] = _validation([_issue("$.deployment", error)])
        return result
    errors = []
    try:
        directory = _directory(state_dir, create=True)
        selected, _, _, _ = _versions(store, evaluation_ref, environment)
        result["environment"] = selected
        bindings, (work, functions, procedure), evaluation = _deployment_providers(
            store, directory, evaluation_ref, runtime, profile, selected, deployment)
        source = evaluation["spec"]["procedure"]["source"]
        probe = {"source": source, "command": ["python", "-c", "pass"], "stdin": None, "resources": []}
        probes = (("functions", functions), ("environment", work)) if profile == "batch" else (("functions", functions),)
        for label, backend in probes:
            if not backend.prepare(probe, [])["ready"]:
                errors.append(_issue("$.deployment." + label, "Fixed Docker image, resources or Linux daemon are unavailable."))
        if profile == "batch" and evaluation["spec"]["budget"]["limits"]:
            from ._batch_support import batch_budget_meters, simulation_budget_meters
            from ._docker_execution_contract import EXECUTION_COUNT_METER

            joint_count = deployment["functions"].get("meterExecutionCount") is True
            if joint_count:
                meters = batch_budget_meters(store, evaluation_ref, runtime, work, work.describe(),
                    procedure_description=procedure.describe(), function_backend=functions,
                    function_description=functions.describe(), environment=selected)
            else:
                meters = simulation_budget_meters(work, work.describe(),
                    procedure_description=procedure.describe(), function_description=functions.describe())
            modes = sorted({limit["enforcement"] for limit in evaluation["spec"]["budget"]["limits"]
                            if limit["meter"] == EXECUTION_COUNT_METER})
            count_limits = [{"meter": EXECUTION_COUNT_METER, "enforcement": mode, "limit": 1}
                            for mode in modes]
            if (not set(modes) <= set(meters.get(EXECUTION_COUNT_METER, {}).get("enforcement", []))
                    or (joint_count and EXECUTION_COUNT_METER not in functions.describe()["meters"])):
                errors.append(_issue("$.deployment.environment",
                    "The reviewed providers do not support joint simulation and Function execution count budgets."
                    if joint_count else "The reviewed providers do not support simulation-only execution count budgets."))
            elif count_limits:
                limited_providers = (("environment", work), ("functions", functions)) if joint_count else (("environment", work),)
                for label, provider in limited_providers:
                    if not provider.prepare(probe, count_limits)["ready"]:
                        errors.append(_issue("$.deployment." + label,
                            f"The fixed Docker {label} provider rejected execution-count preparation."))
        if profile == "interaction":
            from ._local_interaction import candidate_readiness
            from ._local_generator import generator_readiness, resolve_generator

            generator = resolve_generator(store, runtime, deployment, expected=bindings)
            count_limits = []
            if evaluation["spec"]["budget"]["limits"]:
                from ._docker_execution_contract import EXECUTION_COUNT_METER
                from ._interaction_runner import _function_budget_meters

                meters = _function_budget_meters(store, evaluation_ref, functions, work, procedure,
                    generator_backend=generator, background_backend=None, tool_backends=None, environment=selected)
                modes = sorted({limit["enforcement"] for limit in evaluation["spec"]["budget"]["limits"]
                                if limit["meter"] == EXECUTION_COUNT_METER})
                count_limits = [{"meter": EXECUTION_COUNT_METER, "enforcement": mode, "limit": 1}
                                for mode in modes]
                if not set(modes) <= set(meters.get(EXECUTION_COUNT_METER, {}).get("enforcement", [])):
                    path = "$.deployment.functions" if work is None else "$.deployment"
                    errors.append(_issue(path, "The reviewed providers cannot enforce the requested execution count budgets."))
                elif count_limits and not functions.prepare(probe, count_limits)["ready"]:
                    errors.append(_issue("$.deployment.functions", "The fixed Docker Function provider rejected execution-count preparation."))
            errors.extend(candidate_readiness(store, evaluation, work, count_limits=count_limits))
            errors.extend(generator_readiness(store, evaluation, generator))
        procedure_probe = {"program": evaluation["spec"]["procedure"], "start": {
            "type": "program_started", "program_run_id": "review", "role": "procedure",
            "options": evaluation["spec"]["procedure_options"], "evaluation": evaluation["spec"]}, "services": {}}
        if not procedure.prepare(procedure_probe, [])["ready"]:
            errors.append(_issue("$.evaluation.spec.procedure", "Procedure source or fixed Python runtime is unsupported."))
        result["deployment_id"] = _identity(store, directory, evaluation_ref, runtime, profile, selected, deployment, bindings)
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        errors.append(_issue("$.deployment", error))
    result["readiness"] = _validation(errors)
    result["ready"] = not errors
    return result


def _read_manifest(directory, run_id):
    value = _read_json(directory / "launch.json")
    fields = {"format", "store", "state_dir", "run_id", "evaluation_ref", "runtime", "profile", "environment",
              "deployment", "deployment_id", "bindings", "created_at"}
    if value is None or set(value) != fields or value["format"] != _FORMAT or value["state_dir"] != str(directory):
        raise ValueError("Original local Evaluation deployment is missing or malformed.")
    if value["run_id"] != _text(run_id, "run_id"):
        raise ValueError("Requested run does not own this local deployment directory.")
    _text(value["evaluation_ref"], "evaluation_ref", 100)
    if not isinstance(value["environment"], str) or len(value["environment"].encode()) > 2048:
        raise ValueError("Original Environment name exceeds the local controller limit.")
    if value["profile"] not in {"batch", "interaction"} or value["deployment_id"] != _identity(value["store"], directory,
            value["evaluation_ref"], value["runtime"], value["profile"], value["environment"], value["deployment"], value["bindings"]):
        raise ValueError("Original local deployment identity has changed.")
    return value


def _run_snapshot(db, manifest):
    # Compare exact inputs inside SQL without reading provider resolution,
    # authored options, evidence, or full runtime payloads into status memory.
    row = db.execute("SELECT " + ",".join(_RUN_FIELDS) + ", evaluation_version=?, runtime_json=? "
        "FROM evaluation_runs WHERE id=?", (manifest["evaluation_ref"],
        canonical_json_bytes(manifest["runtime"]["spec"]).decode(), manifest["run_id"])).fetchone()
    if row is None:
        return None
    if not row[-1] or not row[-2]:
        raise ValueError("Saved run inputs differ from the original local deployment.")
    return {key: row[key] for key in _RUN_FIELDS}


def _read_run(manifest):
    with read_database(manifest["store"]) as db:
        return _run_snapshot(db, manifest)


def _owner(manifest):
    return {"format": "optpilot.local-evaluation-owner.v1", **{key: manifest[key] for key in
        ("store", "state_dir", "run_id", "evaluation_ref", "deployment_id")}}


def _owner_directory(manifest, *, create=False):
    parent = _directory(Path(manifest["store"]) / ".local-evaluation-owners", create=create)
    return _directory(parent / hashlib.sha256(manifest["run_id"].encode()).hexdigest(), create=create)


def _verify_owner(manifest):
    directory = _owner_directory(manifest)
    if _read_json(directory / "owner.json") != _owner(manifest):
        raise ValueError("Run is owned by another local deployment or its ownership is missing.")


@contextmanager
def _claim_owner(manifest):
    directory = _owner_directory(manifest, create=True)
    # Unlike the driver lock, brief simultaneous prepare requests may wait for
    # this same-run ownership decision; no authored effects occur in this lock.
    descriptor = os.open(directory / ".owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Run ownership lock must be an ordinary file.")
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("Run ownership is being prepared by another controller.") from None
                time.sleep(0.02)
        existing = _read_json(directory / "owner.json")
        expected = _owner(manifest)
        if existing is not None and existing != expected:
            raise ValueError("Run is owned by another local deployment.")
        if existing is None:
            with read_database(manifest["store"]) as db:
                if db.execute("SELECT 1 FROM evaluation_runs WHERE id=?", (manifest["run_id"],)).fetchone():
                    raise ValueError("The run already exists without local ownership; it cannot be claimed.")
            _write_json(directory, "owner.json", expected, exclusive=True)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _cancel(directory, run_id):
    value = _read_json(directory / "cancel.json")
    if value is not None and (set(value) != {"run_id", "requested_at", "settled_at"} or value["run_id"] != run_id or
            not isinstance(value["requested_at"], str) or not 1 <= len(value["requested_at"]) <= 64 or
            (value["settled_at"] is not None and (not isinstance(value["settled_at"], str) or not 1 <= len(value["settled_at"]) <= 64))):
        raise ValueError("Cancellation state belongs to another run or is malformed.")
    return value


def _settle_cancel(directory, run_id):
    value = _cancel(directory, run_id)
    if value is not None and value["settled_at"] is None:
        _write_json(directory, "cancel.json", {**value, "settled_at": _now()})


def _started(directory, run_id):
    value = _read_json(directory / "startup.json")
    if value is not None and (set(value) != {"run_id", "started_at"} or value["run_id"] != run_id):
        raise ValueError("Startup state belongs to another run or is malformed.")
    return value is not None


def prepare_local_evaluation(store, *, state_dir, run_id, evaluation_ref, runtime, profile, environment=None,
                             deployment, expected_deployment_id):
    """Persist approved exact inputs and allocate the run before authored effects.

    Identical retries return the original run. Changed inputs, provider identity
    or review token are rejected; uncertain startup never rewrites run history.
    """
    _posix()
    directory = _directory(state_dir, create=True)
    runtime, deployment = _json(runtime), _json(deployment)
    _text(run_id, "run_id")
    _text(expected_deployment_id, "expected_deployment_id", 100)
    with _controller_lock(directory):
        existing = _read_json(directory / "launch.json")
        selected, _, _, _ = _versions(store, evaluation_ref, environment)
        requested = {"store": str(Path(store).resolve()), "state_dir": str(directory), "run_id": run_id,
                     "evaluation_ref": evaluation_ref, "runtime": runtime, "profile": profile,
                     "environment": selected, "deployment": deployment, "deployment_id": expected_deployment_id}
        if existing is not None:
            manifest = _read_manifest(directory, run_id)
            _verify_owner(manifest)
            if any(manifest[key] != value for key, value in requested.items()):
                raise ValueError("Recovery inputs differ from the original local deployment.")
        else:
            review = inspect_local_deployment(store, evaluation_ref=evaluation_ref, runtime=runtime, profile=profile,
                environment=selected, deployment=deployment, state_dir=directory)
            if not review["ready"]:
                raise ValueError("Local deployment is not ready: " + "; ".join(issue["message"] for key in
                    ("validation", "support", "readiness") for issue in (review[key] or {}).get("errors", [])))
            if review["deployment_id"] != expected_deployment_id:
                raise ValueError("Local deployment changed since review; review the exact deployment again.")
            bindings, _, _ = _deployment_providers(store, directory, evaluation_ref, runtime, profile, selected, deployment)
            if _identity(store, directory, evaluation_ref, runtime, profile, selected, deployment, bindings) != expected_deployment_id:
                raise ValueError("Provider identity changed during preparation.")
            manifest = {**requested, "format": _FORMAT, "bindings": bindings, "created_at": _now()}
        with _claim_owner(manifest):
            if existing is None:
                _write_json(directory, "launch.json", manifest, exclusive=True)
            allocate_evaluation(store, evaluation_ref, runtime, run_id=run_id)
    return local_evaluation_status(state_dir=directory, run_id=run_id)


def local_evaluation_status(*, state_dir, run_id):
    """Read bounded saved facts; controller liveness never implies run success."""
    directory = _directory(state_dir)
    manifest = _read_manifest(directory, run_id)
    _verify_owner(manifest)
    controller = _read_json(directory / "controller.json") or {}
    if set(controller) - {"last_started_at", "last_stopped_at", "last_error"} or any(
            value is not None and (not isinstance(value, str) or len(value) > _MAX_ERROR)
            for value in controller.values()):
        raise ValueError("Controller status is malformed or exceeds its bounded fields.")
    cancel = _cancel(directory, run_id) or {}
    # Ledger and actor observations use one read-only snapshot.
    with read_database(manifest["store"]) as db:
        run = _run_snapshot(db, manifest)
        procedure = None
        if run is not None:
            if run["procedure_run_id"] is not None:
                actor = db.execute("SELECT state_json IS NULL, json_extract(state_json,'$.status'), "
                    "json_extract(state_json,'$.uncertainty') FROM evaluation_actors WHERE run_id=? AND evaluation_run_id=?",
                    (run["procedure_run_id"], run_id)).fetchone()
                if actor is None:
                    raise ValueError("The original Evaluation procedure identity is missing.")
                if not actor[0]:
                    if actor[1] not in _TERMINAL | {"submitted", "accepted", "queued", "running"} or actor[2] not in (0, 1):
                        raise ValueError("Saved procedure status is malformed.")
                    procedure = {"status": actor[1], "uncertainty": bool(actor[2])}
    return {"status": "available", "run_id": run_id, "evaluation_version": manifest["evaluation_ref"],
            "deployment_id": manifest["deployment_id"], "profile": manifest["profile"], "environment": manifest["environment"],
            "controller": {"active": _active(directory), "last_started_at": controller.get("last_started_at"),
                "last_stopped_at": controller.get("last_stopped_at"), "last_error": controller.get("last_error")},
            "cancel": {"requested_at": cancel.get("requested_at"), "settled_at": cancel.get("settled_at")},
            "evaluation": run,
            "procedure": procedure}


def request_local_evaluation_cancel(*, state_dir, run_id):
    """Persist cancellation intent, without claiming that native work terminated."""
    directory = _directory(state_dir)
    manifest = _read_manifest(directory, run_id)
    _verify_owner(manifest)
    current = _cancel(directory, run_id)
    if current is None:
        current = {"run_id": run_id, "requested_at": _now(), "settled_at": None}
        try:
            _write_json(directory, "cancel.json", current, exclusive=True)
        except FileExistsError:
            current = _cancel(directory, run_id)
    run = _read_run(manifest)
    terminal = run is not None and (run["sealed_at"] is not None or run["launch_rejected_at"] is not None)
    if terminal:
        _settle_cancel(directory, run_id)
        current = _cancel(directory, run_id)
    return {**local_evaluation_status(state_dir=directory, run_id=run_id), "accepted": not terminal}


def resume_local_evaluation(*, state_dir, run_id, cancel_event: Callable[[], bool] | None = None, poll_seconds=0.05):
    """Drive the original run; cancel_event stops this controller only.

    Evaluation cancellation is a separate durable request. Unknown native work
    remains pending, including when a controller stops or provider contact fails.
    """
    if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float)) or not math.isfinite(poll_seconds) or not 0 < poll_seconds <= 5:
        raise ValueError("poll_seconds must be greater than 0 and at most 5.")
    directory = _directory(state_dir)
    manifest = _read_manifest(directory, run_id)
    _verify_owner(manifest)
    with _controller_lock(directory):
        controller = {"last_started_at": _now(), "last_stopped_at": None, "last_error": None}
        _write_json(directory, "controller.json", controller)
        runner = None
        try:
            allocate_evaluation(manifest["store"], manifest["evaluation_ref"], manifest["runtime"], run_id=run_id)
            run = _read_run(manifest)
            cancel = _cancel(directory, run_id)
            if run["sealed_at"] is not None or run["launch_rejected_at"] is not None:
                _settle_cancel(directory, run_id)
            elif cancel is not None and run["admitted_at"] is None and not _started(directory, run_id):
                reject_evaluation(manifest["store"], run_id, "Cancelled before provider admission.")
                _settle_cancel(directory, run_id)
            elif cancel_event is None or not cancel_event():
                bindings, (work, functions, procedure), _ = _deployment_providers(manifest["store"], directory,
                    manifest["evaluation_ref"], manifest["runtime"], manifest["profile"], manifest["environment"], manifest["deployment"])
                if bindings != manifest["bindings"]:
                    raise ValueError("Recovery providers differ from the approved exact deployment.")
                # If the controller dies during Adapter startup, admission may
                # still be absent although authored effects happened. Never
                # misclassify that boundary as a safe pre-effects cancellation.
                if not _started(directory, run_id):
                    _write_json(directory, "startup.json", {"run_id": run_id, "started_at": _now()}, exclusive=True)
                arguments = {"state_dir": directory / "controller-state", "procedure_backend": procedure,
                    "function_backend": functions, "initialization_schema": manifest["deployment"]["initializationSchema"],
                    "environment": manifest["environment"], "run_id": run_id}
                if manifest["profile"] == "interaction":
                    from ._interaction_runner import InteractionEvaluationRunner
                    from ._local_interaction import launch_host_resolution
                    from ._local_generator import resolve_generator

                    runner = InteractionEvaluationRunner(manifest["store"], manifest["evaluation_ref"], manifest["runtime"],
                        candidate_backend=work,
                        generator_backend=resolve_generator(manifest["store"], manifest["runtime"], manifest["deployment"], expected=bindings),
                        approved_host_resolution=launch_host_resolution(bindings["adapter_host"], run_id), **arguments)
                else:
                    from ._batch_runner import BatchEvaluationRunner

                    runner = BatchEvaluationRunner(manifest["store"], manifest["evaluation_ref"], manifest["runtime"],
                        simulation_backend=work, **arguments)
                while cancel_event is None or not cancel_event():
                    if _cancel(directory, run_id) is not None:
                        execution = read_execution(manifest["store"], runner.procedure_execution_id)
                        state = execution["state"]
                        if (state["status"] not in _TERMINAL or state["uncertainty"]) and execution["backend_execution_id"]:
                            # Reconcile on every drive; a previous accepted/unknown
                            # reply is never substituted for confirmed termination.
                            procedure.cancel(execution["backend_execution_id"])
                    outcome = runner.step()
                    if outcome["run"]["sealed_at"] is not None:
                        _settle_cancel(directory, run_id)
                        break
                    time.sleep(poll_seconds)
        except BaseException as error:
            controller["last_error"] = str(error)[:_MAX_ERROR]
            raise
        finally:
            try:
                if runner is not None:
                    runner.close()
            finally:
                controller["last_stopped_at"] = _now()
                _write_json(directory, "controller.json", controller)
    return local_evaluation_status(state_dir=directory, run_id=run_id)


def launch_local_evaluation(store, *, state_dir, run_id, evaluation_ref, runtime, profile, environment=None,
                            deployment, expected_deployment_id, cancel_event=None, poll_seconds=0.05):
    """Prepare explicitly approved inputs, then synchronously drive that same run."""
    prepare_local_evaluation(store, state_dir=state_dir, run_id=run_id, evaluation_ref=evaluation_ref, runtime=runtime,
        profile=profile, environment=environment, deployment=deployment, expected_deployment_id=expected_deployment_id)
    return resume_local_evaluation(state_dir=state_dir, run_id=run_id, cancel_event=cancel_event, poll_seconds=poll_seconds)
