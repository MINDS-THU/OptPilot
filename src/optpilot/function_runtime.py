"""Execute admitted FunctionRefs through the durable isolated batch backend.

The trusted caller supplies explicit grants before computation admission. This
bridge has no credential or program-service channel and does not infer grants
from reference-shaped business JSON. Backend preparation fixes its image,
worker, isolation profile and resource content before any submission occurs.
An unfinished calculation always recovers its original backend submission.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import time

try:
    import fcntl
except ImportError:
    fcntl = None

from ._content_identity import request_digest
from ._docker_execution_contract import MAX_SCORE_STDIN_BYTES, admission_deadline, finite_deadline
from ._evaluation_computations import (
    _owned_function, computation_measurement_ids, finish_computation, read_computation, record_computation_attempt,
)
from ._evaluation_executions import _binding, _description, _prepared, read_execution, update_execution
from ._evaluation_execution_deadlines import (
    execution_deadline, hard_terminal, prepare_guarded, require_window, validate_preparation,
)
from ._evaluation_store import get_run, json_copy
from ._experiment_store import database, encode
from ._execution_use_runtime import observe_execution_use
from ._evaluation_budget_reservations import BudgetAdmissionRejected, find_budget_reservation
from . import _function_budget
from .definition_resources import freeze_file, verify_resource
from .sdk.protocol import ProtocolError, decode_json, encode_json


_FORMAT = "optpilot.function-runtime.v1"
_MAX_BYTES = 16 * 1024 * 1024
_TERMINAL = ("succeeded", "failed", "cancelled", "rejected")
_RESOLUTION_FIELDS = {
    "format", "implementation", "function", "input_digest", "grants", "limits",
    "backend_binding", "backend_description", "prepared",
}
_RAW_FIELDS = {
    "exit_code", "stdout", "stderr", "stdout_bytes", "stderr_bytes",
    "stdout_truncated", "stderr_truncated", "timed_out", "cancelled", "launch_error",
}


class FunctionRuntimeUnavailable(ValueError):
    """The selected fixed backend cannot currently prepare this computation."""


@contextmanager
def _computation_lock(store, computation_id):
    """Crash-released local serialization, not a second persistence authority."""
    if fcntl is None:
        raise FunctionRuntimeUnavailable("This local function runtime requires POSIX file locks.")
    directory = Path(store) / ".function-runtime-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Function recovery locks require a private ordinary directory.")
    name = hashlib.sha256(computation_id.encode("utf-8")).hexdigest() + ".lock"
    descriptor = os.open(directory / name, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Function recovery lock must be an ordinary file.")
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise FunctionRuntimeUnavailable("Another client is reconciling this computation.") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def _byte_limit(value, label):
    if type(value) is not int or not 1 <= value <= _MAX_BYTES:
        raise ValueError(f"{label} must be an integer between 1 and {_MAX_BYTES}.")
    return value


def _input_refs(value):
    refs, pending = set(), [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if set(item) == {"class", "ref"} and item["class"] in ("File", "Directory"):
                if isinstance(item["ref"], str) and item["ref"]:
                    refs.add((item["class"], item["ref"]))
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return refs


def _grants(db, input, grants):
    if not isinstance(grants, (list, tuple)):
        raise ValueError("grants must be an explicit resource array.")
    available, retained = _input_refs(input), {}
    for grant in json_copy(list(grants)):
        if not isinstance(grant, dict) or set(grant) != {"class", "ref"}:
            raise ValueError("Every grant must be an exact FileRef or DirectoryRef.")
        verify_resource(db, grant)
        if (grant["class"], grant["ref"]) not in available:
            raise ValueError("A resource grant must occur exactly in this function's input.")
        if grant["ref"] in retained:
            raise ValueError("Duplicate resource grant.")
        retained[grant["ref"]] = grant
    return [retained[key] for key in sorted(retained)]


def _native_input(function, input, grants):
    return {"source": function["source"], "command": function["command"], "stdin": input, "resources": grants}


def _function_preparer(backend, pointer, limits):
    if pointer == "/spec/score/compute" and limits["max_input_bytes"] == MAX_SCORE_STDIN_BYTES:
        prepare_score = getattr(backend, "prepare_score", None)
        if callable(prepare_score):
            return prepare_score
    return backend.prepare


def _prepare_function(prepare, native_input, applied_limits=()):
    """Recheck preflight readiness before giving up on the same fixed input."""
    for delay in (0, 0.05, 0.15):
        if delay:
            time.sleep(delay)
        prepared = json_copy(prepare(native_input, list(applied_limits)))
        _prepared(prepared)
        if prepared["ready"]:
            return prepared
    raise FunctionRuntimeUnavailable("Function runtime preparation failed: " + encode(prepared["issues"]))


def _admission_estimate(value):
    if type(value) not in (float, int) or value < 0:
        raise ValueError("The wall-time estimate must be a finite nonnegative duration.")
    try:
        return finite_deadline(value)
    except ValueError as error:
        raise ValueError("The wall-time estimate must be a finite nonnegative duration.") from error


def _check_guarded_request(request, native_input, deadline):
    if type(request) is not dict or encode(request.get("deadline")) != encode(deadline):
        raise ValueError("The fixed native function request has a different wall-time deadline.")
    if encode(request.get("input")) != encode(native_input):
        raise ValueError("The fixed native function request has different program input.")


def _guarded_preparation(prepare, native_input, baseline, applied_limits, deadline, estimate):
    estimates = [value for value in (baseline["estimates"].get("wall_time_seconds"), estimate) if value is not None]
    if not estimates:
        raise FunctionRuntimeUnavailable("A wall-time admission deadline requires a trusted duration estimate.")
    estimate = max(_admission_estimate(value) for value in estimates)
    prepared = _prepare_function(prepare, native_input, applied_limits)
    _check_guarded_request(prepared["request"], native_input, deadline)
    now = time.time()
    if now >= deadline or estimate > deadline - now:
        raise FunctionRuntimeUnavailable("The estimated function duration does not fit the wall-time admission deadline.")
    return prepared, {"applied_limits": applied_limits, "estimate_seconds": estimate}


def resolve_function_runtime(
    store, evaluation_run_id, *, owner_version, function_pointer, input, backend,
    grants=(), max_input_bytes=1024 * 1024, max_output_bytes=65536, applied_limits=(), wall_time_estimate=None,
):
    """Fix the resolution passed unchanged to ``admit_computation``.

    Source code is the declared FunctionRef in the Evaluation's fixed closure.
    Input resource grants are trusted authorizations, never inferred from input.
    Extra/duplicate grants and unsupported backend capabilities are rejected
    before admission or effects. JSON input/output nesting is bounded to 64.
    The bounded admission path uses a provider estimate or an explicit trusted
    estimate in seconds. The backend must freeze the absolute native cutoff.
    """
    limits = {"max_input_bytes": _byte_limit(max_input_bytes, "max_input_bytes"),
              "max_output_bytes": _byte_limit(max_output_bytes, "max_output_bytes"), "max_json_depth": 64}
    if fcntl is None:
        raise FunctionRuntimeUnavailable("This local function runtime requires POSIX file locks.")
    if type(applied_limits) not in (list, tuple):
        raise ValueError("applied_limits must be an explicit limit array.")
    applied_limits = json_copy(list(applied_limits))
    deadline = admission_deadline(applied_limits)
    if wall_time_estimate is not None:
        if deadline is None:
            raise ValueError("A wall-time estimate requires an admission deadline.")
        wall_time_estimate = _admission_estimate(wall_time_estimate)
    input = decode_json(encode_json(input, max_bytes=limits["max_input_bytes"]), max_bytes=limits["max_input_bytes"])
    with database(store) as db:
        db.execute("BEGIN")
        run = get_run(db, evaluation_run_id)
        function = json_copy(_owned_function(db, run, owner_version, function_pointer))
        authorized = _grants(db, input, grants)
    binding = json_copy(backend.binding(store))
    if binding.get("credentials") != {}:
        raise ValueError("The bounded FunctionRef backend must not have credentials.")
    description = json_copy(backend.open())
    native_input = _native_input(function, input, authorized)
    prepare = _function_preparer(backend, function_pointer, limits)
    prepared = _prepare_function(prepare, native_input)
    admission = {}
    if deadline is not None:
        if not callable(getattr(backend, "submission_result", None)):
            raise FunctionRuntimeUnavailable("The deadline backend must expose results by submission identity.")
        prepared, admission = _guarded_preparation(prepare, native_input, prepared, applied_limits, deadline, wall_time_estimate)
    _description(description)
    with database(store) as db:
        db.execute("BEGIN")
        _binding(db, binding, description)
    return {"format": _FORMAT, "implementation": freeze_file(store, Path(__file__)),
            "function": function, "input_digest": request_digest(input), "grants": authorized, "limits": limits,
            "backend_binding": binding, "backend_description": description, "prepared": prepared,
            **({"wall_time_admission": admission} if admission else {})}


def _fixed_resolution(store, computation):
    resolution = computation["resolution"]
    if (not isinstance(resolution, dict)
            or not _RESOLUTION_FIELDS <= resolution.keys() <= _RESOLUTION_FIELDS | {"wall_time_admission"}
            or resolution["format"] != _FORMAT):
        raise ValueError("The computation requires a fixed FunctionRef runtime resolution before admission.")
    limits = resolution["limits"]
    if not isinstance(limits, dict) or set(limits) != {"max_input_bytes", "max_output_bytes", "max_json_depth"}:
        raise ValueError("Invalid fixed FunctionRef limits.")
    for label in ("max_input_bytes", "max_output_bytes"):
        _byte_limit(limits[label], label)
    if type(limits["max_json_depth"]) is not int or limits["max_json_depth"] != 64:
        raise ValueError("Unsupported FunctionRef JSON depth limit.")
    encode_json(computation["input"], max_bytes=limits["max_input_bytes"])
    if request_digest(computation["input"]) != resolution["input_digest"]:
        raise ValueError("Runtime preparation is bound to a different function input.")
    with database(store) as db:
        db.execute("BEGIN")
        function = _owned_function(db, get_run(db, computation["evaluation_run_id"]),
                                   computation["owner_version"], computation["function_pointer"])
        if function != resolution["function"]:
            raise ValueError("Runtime resolution differs from the fixed declared FunctionRef.")
        grants = _grants(db, computation["input"], resolution["grants"])
        if grants != resolution["grants"]:
            raise ValueError("Saved resource grants are not in canonical order.")
        verify_resource(db, resolution["implementation"])
        _description(resolution["backend_description"])
        _prepared(resolution["prepared"])
        _binding(db, resolution["backend_binding"], resolution["backend_description"])
    if "wall_time_admission" in resolution:
        admission = resolution["wall_time_admission"]
        if type(admission) is not dict or set(admission) != {"applied_limits", "estimate_seconds"}:
            raise ValueError("Invalid fixed function wall-time admission.")
        deadline = admission_deadline(admission["applied_limits"])
        _admission_estimate(admission["estimate_seconds"])
        if deadline is None:
            raise ValueError("The function wall-time admission requires a deadline.")
        _check_guarded_request(resolution["prepared"].get("request"), _native_input(function, computation["input"], grants), deadline)
    if resolution["backend_binding"].get("credentials") != {}:
        raise ValueError("FunctionRef execution cannot receive backend credentials.")
    return resolution


def _validate_provider(store, computation, resolution, backend, *, prepare):
    if resolution["implementation"] != freeze_file(store, Path(__file__)):
        raise ValueError("This bridge implementation differs from the computation's fixed runtime.")
    if encode(backend.binding(store)) != encode(resolution["backend_binding"]):
        raise ValueError("Backend binding differs from the computation's fixed runtime.")
    if encode(backend.describe()) != encode(resolution["backend_description"]):
        raise ValueError("Backend description differs from the computation's fixed runtime.")
    if "wall_time_admission" in resolution:
        if not callable(getattr(backend, "submission_result", None)):
            raise FunctionRuntimeUnavailable("The deadline backend cannot reconcile by submission identity.")
        # The backend owns cutoff reconciliation. An expired repeat prepare
        # would hide a confirmed rejection or an earlier native effect.
    elif prepare:
        prepare_input = _function_preparer(backend, computation["function_pointer"], resolution["limits"])
        prepared = json_copy(prepare_input(_native_input(resolution["function"], computation["input"], resolution["grants"]), []))
        if prepared.get("ready") is not True:
            raise FunctionRuntimeUnavailable("Fixed function runtime is unavailable: " + encode(prepared.get("issues", [])))
        if encode(prepared) != encode(resolution["prepared"]):
            raise ValueError("Native preparation differs from the computation's fixed function, input or runtime.")


def _saved_execution(store, computation, resolution, submission_id, *, deadline=None):
    with database(store) as db:
        row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                         (resolution["backend_description"]["backend_id"], submission_id)).fetchone()
    execution = None if row is None else read_execution(store, row["execution_id"])
    if computation["attempts"] and (execution is None or computation["attempts"] != [execution["execution_id"]]):
        raise ValueError("This bounded runtime cannot replace another computation execution attempt.")
    if execution is not None:
        expected = {key: resolution[key] for key in ("backend_binding", "backend_description")}
        hold = _computation_hold(store, execution)
        if deadline is not None:
            validate_preparation(execution["prepared"], resolution["prepared"], deadline)
        elif hold is None:
            expected["prepared"] = resolution["prepared"]
        elif encode(hold["input"]["prepared"]) != encode(resolution["prepared"]):
            raise ValueError("Saved execution differs from the FunctionRef budget's original preparation.")
        expected.update(input=_native_input(resolution["function"], computation["input"], resolution["grants"]),
                        cause_journal_id=computation["cause_journal_id"])
        if any(encode(execution[key]) != encode(value) for key, value in expected.items()) or (
                {"kind": "evaluation_run", "id": computation["evaluation_run_id"]} not in execution["links"]):
            raise ValueError("Saved execution differs from the computation's original fixed intent.")
    return execution


def _raw_result(value, limit):
    if not isinstance(value, dict) or set(value) != _RAW_FIELDS:
        raise ValueError("Malformed native function result fields.")
    if value["exit_code"] is not None and type(value["exit_code"]) is not int:
        raise ValueError("Malformed native exit code.")
    for name in ("stdout_truncated", "stderr_truncated", "timed_out", "cancelled"):
        if type(value[name]) is not bool:
            raise ValueError("Malformed native output flags.")
    if value["launch_error"] is not None and not isinstance(value["launch_error"], str):
        raise ValueError("Malformed native launch error.")
    for name in ("stdout", "stderr"):
        if not isinstance(value[name], str) or type(value[name + "_bytes"]) is not int or value[name + "_bytes"] < 0:
            raise ValueError("Malformed native output evidence.")
        encoded = value[name].encode("utf-8")
        if len(encoded) > limit:
            raise ValueError("Native output exceeds the fixed bridge byte limit.")
        if not value[name + "_truncated"] and len(encoded) != value[name + "_bytes"]:
            raise ValueError("Native output byte count disagrees with its retained text.")
    return value


def _diagnostics(value, limit):
    """Bound failure diagnostics even when a provider violates its own schema."""
    if not isinstance(value, dict):
        return None
    result = {}
    for name in _RAW_FIELDS:
        item = value.get(name)
        if isinstance(item, str):
            result[name] = item.encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")
        elif item is None or type(item) in (int, bool):
            result[name] = item
    return result


def _finish_observation(store, computation, execution, limit):
    state, result = execution["state"], execution["result"]
    if state["status"] not in _TERMINAL or state["uncertainty"] or result["status"] == "pending" or not hard_terminal(execution):
        return read_computation(store, computation["computation_id"])
    if result["status"] == "unavailable" and _deadline_rejected(computation, execution):
        return finish_computation(store, computation["computation_id"], error={
            "code": "deadline_expired", "message": "The fixed wall-time deadline prevented the function from starting.",
            "execution_id": execution["execution_id"],
        })
    raw, code, message = result.get("value"), None, None
    if (isinstance(execution["request"], dict) and "hard_deadline" in execution["request"]
            and state["status"] in ("failed", "cancelled") and result["status"] == "incomplete"
            and raw is None and "hard_stop" in state["native"]):
        # The native supervisor can end the entire PID namespace before the
        # guardian writes its envelope. Keep the incomplete result as-is.
        return finish_computation(store, computation["computation_id"], error={
            "code": "execution_failed", "message": "Native termination was confirmed without complete function output.",
            "execution_id": execution["execution_id"], "hard_stop": state["native"]["hard_stop"],
        })
    if result["status"] == "incomplete" and not (
        isinstance(raw, dict) and (
            isinstance(raw.get("launch_error"), str)
            or any(raw.get(flag) is True for flag in ("stdout_truncated", "stderr_truncated", "timed_out", "cancelled"))
            or (type(raw.get("exit_code")) is int and raw["exit_code"] != 0)
        )
    ):
        # Missing or partially retrieved output is not a failed calculation.
        # Keep reading the original execution; never repeat its side effects.
        return read_computation(store, computation["computation_id"])
    try:
        if result["status"] != "available":
            code = "backend_result_" + result["status"]
            raise ValueError("The backend did not acquire complete function output.")
        value = _raw_result(raw, limit)
        if value["launch_error"] is not None:
            code = "launch_error"
            raise ValueError("The function could not be launched or its output could not be decoded.")
        if value["timed_out"] or value["cancelled"]:
            code = "timed_out" if value["timed_out"] else "cancelled"
            raise ValueError("The function was stopped before completing normally.")
        if value["stdout_truncated"] or value["stderr_truncated"]:
            code = "output_limit"
            raise ValueError("Function output exceeded its fixed byte limit.")
        if value["exit_code"] != 0 or state["status"] != "succeeded":
            code = "nonzero_exit" if value["exit_code"] not in (None, 0) else "execution_failed"
            raise ValueError("The function did not complete successfully.")
        output = decode_json(value["stdout"].encode("utf-8"), max_bytes=limit)
    except (ValueError, UnicodeError, RecursionError) as error:
        code = code or ("invalid_json_output" if isinstance(error, ProtocolError) else "backend_protocol_error")
        message = str(error)[:1024]
    if code is None:
        return finish_computation(store, computation["computation_id"], output=output)
    return finish_computation(store, computation["computation_id"], error={
        "code": code, "message": message, "execution_id": execution["execution_id"],
        "diagnostics": _diagnostics(raw, limit), "issues": [str(item)[:1024] for item in result["issues"][:16]],
    })


def _deadline_rejected(computation, execution):
    state = execution["state"]
    if isinstance(execution["request"], dict) and "hard_deadline" in execution["request"]:
        return state["status"] == "rejected" and hard_terminal(execution)
    if ("wall_time_admission" not in computation["resolution"] or state["status"] != "rejected" or state["uncertainty"]
            or not isinstance(state["native"], dict) or state["native"].get("reason") != "deadline_expired"):
        return False
    native = state["native"]
    deadline = execution["request"]["deadline"]
    native_id = execution["backend_execution_id"]
    if (encode(native.get("deadline")) != encode(deadline) or finite_deadline(native.get("observed_at")) < deadline
            or native.get("prevented") != ("create" if native_id is None else "start") or native.get("container_id") != native_id):
        raise ValueError("The deadline rejection differs from the original native function request.")
    return True


def run_computation(store, computation_id, *, backend):
    """Submit/reconcile one recorded computation, returning its durable record.

    Call again to reconcile pending work. Client interruption, missing backend
    response or uncertain termination never creates another execution attempt.
    A terminal computation returns its original result. Final budget metering
    may be reconciled independently under the same execution identity.
    """
    computation = read_computation(store, computation_id)
    if computation["finished_at"] is not None:
        if not any(_computation_hold(store, read_execution(store, identity)) for identity in computation["attempts"]):
            _finish_execution_use(store, computation)
            return computation
    with _computation_lock(store, computation_id):
        return _run_computation(store, computation_id, backend)


def _finish_execution_use(store, computation):
    measurements = computation_measurement_ids(store, computation["computation_id"])
    for identity in computation["attempts"]:
        _finish_observed_execution_use(store, measurements, read_execution(store, identity))


def _computation_hold(store, execution):
    if _function_budget.has_cumulative_meter(execution["backend_description"]):
        return find_budget_reservation(store, execution["backend_id"], execution["submission_id"])
    return None


def _finish_observed_execution_use(store, measurements, execution):
    if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"] and hard_terminal(execution):
        observe_execution_use(store, measurements, execution["execution_id"], finished=True, include_measurement=False)


def _run_computation(store, computation_id, backend):
    computation = read_computation(store, computation_id)
    if computation["finished_at"] is not None:
        _finish_execution_use(store, computation)
        for identity in computation["attempts"]:
            _function_budget.settle(store, read_execution(store, identity), backend)
        return computation
    measurements = computation_measurement_ids(store, computation_id)
    resolution = _fixed_resolution(store, computation)
    submission_id = "function:" + computation_id
    links = [{"kind": "evaluation_run", "id": computation["evaluation_run_id"]},
             *({"kind": "measurement", "id": identity} for identity in measurements)]
    try:
        deadline = execution_deadline(store, computation["evaluation_run_id"], submission_id, links,
                                      computation["cause_journal_id"])
        if deadline is not None and "wall_time_admission" in resolution:
            raise BudgetAdmissionRejected("Hard wall-time with an additional function admission clock is unsupported.")
    except BudgetAdmissionRejected as error:
        if computation["attempts"]:
            raise
        return finish_computation(store, computation_id, error={"code": "budget_admission_rejected", "message": str(error)})
    execution = _saved_execution(store, computation, resolution, submission_id, deadline=deadline)
    if execution is None and deadline is not None:
        try:
            require_window(deadline)
        except BudgetAdmissionRejected as error:
            return finish_computation(store, computation_id, error={"code": "deadline_expired", "message": str(error)})
    if execution is not None:
        hold = _computation_hold(store, execution)
        _function_budget.stage(store, hold, execution)
        record_computation_attempt(store, computation_id, execution["execution_id"])
        observe_execution_use(store, measurements, execution["execution_id"], include_measurement=False)
        _finish_observed_execution_use(store, measurements, execution)
        recovered = _finish_observation(store, computation, execution, resolution["limits"]["max_output_bytes"])
        if recovered["finished_at"] is not None:
            _function_budget.settle(store, execution, backend)
            return recovered
    try:
        _validate_provider(store, computation, resolution, backend, prepare=execution is None)
    except FunctionRuntimeUnavailable:
        # The calculation already has a fixed, previously verified preparation.
        # Keep it pending until this backend confirms the same request again.
        return computation
    if execution is None:
        native = _native_input(resolution["function"], computation["input"], resolution["grants"])
        prepare = _function_preparer(backend, computation["function_pointer"], resolution["limits"])
        try:
            if deadline is not None:
                guarded = prepare_guarded(backend, prepare, native, resolution["prepared"], deadline)
                resolution = {**resolution, "prepared": guarded}
            execution = _function_budget.prepare(store, computation, resolution, submission_id, native, links, backend, prepare)
        except BudgetAdmissionRejected as error:
            return finish_computation(store, computation_id, error={"code": "budget_admission_rejected", "message": str(error)})
        record_computation_attempt(store, computation_id, execution["execution_id"])
        observe_execution_use(store, measurements, execution["execution_id"], include_measurement=False)
    state = json_copy(backend.submit(submission_id, execution["request"]))
    if state.get("uncertainty") and state.get("status") != execution["state"]["status"]:
        state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
    execution = update_execution(store, execution["execution_id"], state=state)
    if deadline is not None:
        from ._docker_execution_supervisor import ensure_supervised

        ensure_supervised(backend, execution)
    _finish_observed_execution_use(store, measurements, execution)
    native_id = execution["backend_execution_id"]
    if _deadline_rejected(computation, execution):
        execution = update_execution(store, execution["execution_id"], result=backend.submission_result(submission_id))
    elif native_id is not None:
        from .docker_execution_backend import DockerExecutionBackend

        if type(backend) is DockerExecutionBackend:
            result, observed = backend._result_with_observation(submission_id, native_id)
            if observed is not None and (observed.get("backend_execution_id") != native_id
                                         or observed.get("status") not in _TERMINAL or observed.get("uncertainty")):
                raise ValueError("The Function result observation differs from its original native execution.")
            execution = update_execution(store, execution["execution_id"], state=observed, result=result)
            if observed is not None and (state.get("status") not in _TERMINAL or state.get("uncertainty")):
                _finish_observed_execution_use(store, measurements, execution)
        else:
            execution = update_execution(store, execution["execution_id"], result=backend.results(native_id))
    _function_budget.settle(store, execution, backend)
    return _finish_observation(store, computation, execution, resolution["limits"]["max_output_bytes"])


def reconcile_function_budgets(store, run_id, backend):
    """Retry final metering even after a computation's output has been consumed."""
    with database(store) as db:
        pending = [row[0] for row in db.execute("""SELECT c.computation_id FROM evaluation_computations c
            JOIN evaluation_budget_reservations r ON r.submission_id='function:'||c.computation_id
            WHERE c.evaluation_run_id=? AND r.evaluation_run_id=c.evaluation_run_id
              AND r.closed_at IS NULL AND c.finished_at IS NOT NULL""", (run_id,))]
    for identity in pending:
        run_computation(store, identity, backend=backend)
