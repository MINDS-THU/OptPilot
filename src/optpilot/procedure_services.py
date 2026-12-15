"""Permissioned, journaled procedure service dispatch through real FunctionRefs.

Handlers are trusted replay-safe coordinators: they receive the original Core
journal ID and must reconcile effects by that identity. This gateway does not
make arbitrary callbacks exactly-once. A handler exception or malformed result
remains unconfirmed; it never invents an outcome after possible effects.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import os
from pathlib import Path
import time

try:
    import fcntl
except ImportError:
    fcntl = None

from ._content_identity import request_digest
from ._evaluation_computations import admit_computation, read_computation
from ._evaluation_requests import (
    _accept_request, _read_request, reconcile_request, validate_method_result,
)
from ._evaluation_store import IdentityConflict, fixed_definition, get_actor, get_run
from ._experiment_store import database, encode, transaction
from ._procedure_contract import SERVICE_FIELDS, bounded, copy, request_value, service_error
from .definition_resources import freeze_file, verify_resource
from .definition_store import read_definition
from .function_runtime import resolve_function_runtime, run_computation
from .sdk.protocol import _validator, error_result


FORMAT = "optpilot.procedure-services.v1"
_KEY = "procedure_service"


@dataclass(frozen=True)
class ProcedureService:
    """A fixed schema and replay-safe handler implementation.

    handler(store, journal_id, params) returns MethodResult. revision and binding
    identify semantic configuration not represented by the Python module bytes.
    Mutable business state is read/reconciled through the durable journal ID.
    """

    params_schema: object
    result_schema: object
    handler: object
    revision: str = "v1"
    binding: object = field(default_factory=dict)

    def __post_init__(self):
        if not callable(self.handler) or not isinstance(self.revision, str) or not self.revision:
            raise ValueError("ProcedureService requires a callable and nonempty revision.")
        object.__setattr__(self, "_params", _validator(self.params_schema))
        object.__setattr__(self, "_result", _validator(self.result_schema))
        object.__setattr__(self, "_binding", copy(self.binding))

    def contract(self, store):
        target = self.handler.__func__ if inspect.ismethod(self.handler) else self.handler
        filename = inspect.getsourcefile(target)
        if filename is None or not Path(filename).is_file():
            raise ValueError("A service handler must identify real saved Python implementation source.")
        return {"params_schema": copy(self._params.schema), "result_schema": copy(self._result.schema),
                "revision": self.revision, "binding": copy(self._binding),
                "implementation": freeze_file(store, filename), "callable": target.__qualname__}


def procedure_service_resolution(store, services, *, evaluation_version, permission_backend):
    """Freeze this before Evaluation admission and before starting its procedure."""
    if type(services) is not dict or set(services) - set(SERVICE_FIELDS):
        raise ValueError("Only article procedure/shared services can be registered.")
    if any(not isinstance(service, ProcedureService) for service in services.values()):
        raise ValueError("Each service needs an explicit ProcedureService contract.")
    evaluation = read_definition(store, evaluation_version, expected_kind="Evaluation")["document"]["spec"]
    from . import _procedure_contract
    return {"format": FORMAT,
            "implementation": {"gateway": freeze_file(store, Path(__file__)),
                               "protocol": freeze_file(store, Path(_procedure_contract.__file__))},
            "services": {name: service.contract(store) for name, service in sorted(services.items())},
            "permissions": {"owner_version": evaluation_version, "function": copy(evaluation["permissions"]),
                            "backend_binding": copy(permission_backend.binding(store)),
                            "backend_description": copy(permission_backend.describe())}}


@contextmanager
def _lock(store, evaluation_run_id, actor_id, request_id):
    if fcntl is None:
        raise NotImplementedError("The procedure gateway currently requires POSIX flock.")
    directory = Path(store) / ".procedure-service-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Service locks require an ordinary private directory.")
    key = hashlib.sha256(encode([evaluation_run_id, actor_id, request_id]).encode()).hexdigest()
    descriptor = os.open(directory / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("The original service request is still processing.") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


class ProcedureServiceGateway:
    def __init__(self, store, evaluation_run_id, services, permission_backend):
        self.store, self.evaluation_run_id = store, evaluation_run_id
        self.services, self.permission_backend = dict(services), permission_backend
        if any(not isinstance(value, ProcedureService) for value in self.services.values()):
            raise ValueError("Gateway handlers must carry explicit ProcedureService contracts.")

    def _scope(self, db, actor_id):
        run = get_run(db, self.evaluation_run_id)
        actor = get_actor(db, actor_id)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        if (run["admitted_at"] is None or run["procedure_run_id"] != actor_id
                or actor["evaluation_run_id"] != self.evaluation_run_id or actor["role"] != "procedure"
                or actor["managed"] or actor["definition_version"] != run["evaluation_version"]
                or actor["definition_pointer"] != "/spec/procedure"
                or json.loads(actor["options_json"]) != evaluation["procedure_options"]):
            raise ValueError("Service caller is not this Evaluation's exact admitted procedure.")
        resolution = json.loads(run["resolution_json"]).get("procedure_services")
        if (type(resolution) is not dict or set(resolution) != {"format", "implementation", "services", "permissions"}
                or resolution["format"] != FORMAT):
            raise ValueError("Procedure services were not fixed before Evaluation admission.")
        permission = resolution["permissions"]
        if permission.get("owner_version") != run["evaluation_version"] or permission.get("function") != evaluation["permissions"]:
            raise ValueError("Admitted permission source differs from the fixed Evaluation.")
        for resource in resolution["implementation"].values():
            verify_resource(db, resource)
        for service in resolution["services"].values():
            verify_resource(db, service["implementation"])
        return dict(run), dict(actor), evaluation, resolution

    def _admit(self, actor_id, request):
        conflict = None
        with database(self.store) as db, transaction(db):
            run, actor, _, resolution = self._scope(db, actor_id)
            existing = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='service' "
                                  "AND scope_id=? AND request_id=?", (actor_id, request["id"])).fetchone()
            if existing is None and (run["activity_ended_at"] is not None or run["sealed_at"] is not None
                                     or actor["activity_ended_at"] is not None):
                return None, resolution, error_result("rejected", "activity_ended", "Evaluation activity has ended.")
            record, conflict = _accept_request(db, channel="service", scope_id=actor_id,
                request_id=request["id"], method=request["method"], params=request["params"],
                evaluation_run_id=self.evaluation_run_id, actor_run_id=actor_id,
                environment_version=None, connection_id=None, parent_journal_id=None, step_key=None)
        if conflict is not None:
            raise conflict
        return record, resolution, None

    def _current_contract(self, resolution):
        if self.permission_backend is None:
            from . import _procedure_contract
            current = {"format": FORMAT, "permissions": resolution["permissions"],
                       "implementation": {"gateway": freeze_file(self.store, Path(__file__)),
                                          "protocol": freeze_file(self.store, Path(_procedure_contract.__file__))},
                       "services": {name: value.contract(self.store) for name, value in sorted(self.services.items())}}
        else:
            current = procedure_service_resolution(self.store, self.services,
                evaluation_version=resolution["permissions"]["owner_version"], permission_backend=self.permission_backend)
        if encode(current) != encode(resolution):
            raise ValueError("Gateway, handler, permission source or runtime differs from admitted service resolution.")

    def _receipt(self, journal_id, resolution, *, computation_id=None, dispatch=False):
        with database(self.store) as db, transaction(db):
            request = _read_request(db, journal_id)
            run = get_run(db, self.evaluation_run_id)
            actor = get_actor(db, request["actor_run_id"])
            progress = request["progress"]
            receipt = progress.get(_KEY)
            digest = request_digest(resolution)
            if receipt is None:
                receipt = {"format": FORMAT, "contract_digest": digest, "permissions_computation_id": None,
                           "handler_dispatched": False, "dispatched_at": None}
            elif (set(receipt) != {"format", "contract_digest", "permissions_computation_id", "handler_dispatched", "dispatched_at"}
                  or receipt["format"] != FORMAT or receipt["contract_digest"] != digest):
                raise ValueError("Saved procedure service receipt differs from admitted contract.")
            if computation_id is not None:
                if receipt["permissions_computation_id"] not in (None, computation_id):
                    raise ValueError("Original permission computation cannot be replaced.")
                receipt["permissions_computation_id"] = computation_id
            if dispatch and not receipt["handler_dispatched"]:
                if (run["activity_ended_at"] is not None or run["sealed_at"] is not None
                        or actor["activity_ended_at"] is not None):
                    return None
                receipt["handler_dispatched"] = True
                receipt["dispatched_at"] = time.time()
            progress[_KEY] = receipt
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), journal_id))
        return receipt

    def _permission(self, actor_id, record, resolution):
        journal_id = record["journal_id"]
        cause = "service:" + journal_id + ":permissions"
        access = {"principal": {"role": "procedure", "run_id": actor_id},
                  "service": record["method"], "arguments": copy(record["params"])}
        with database(self.store) as db:
            row = db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                             (self.evaluation_run_id, cause)).fetchone()
            run = dict(get_run(db, self.evaluation_run_id))
            actor = dict(get_actor(db, actor_id))
        if row is None:
            if (run["activity_ended_at"] is not None or run["sealed_at"] is not None
                    or actor["activity_ended_at"] is not None):
                return error_result("rejected", "activity_ended", "No new permission computation can start after activity ends.")
            fixed = resolve_function_runtime(self.store, self.evaluation_run_id,
                owner_version=resolution["permissions"]["owner_version"], function_pointer="/spec/permissions",
                input=access, grants=[], backend=self.permission_backend)
            if (fixed["backend_binding"] != resolution["permissions"]["backend_binding"]
                    or fixed["backend_description"] != resolution["permissions"]["backend_description"]):
                raise ValueError("Resolved permission backend differs from Evaluation admission.")
            computation = admit_computation(self.store, self.evaluation_run_id, purpose="permissions",
                owner_version=resolution["permissions"]["owner_version"], function_pointer="/spec/permissions",
                cause_key=cause, input=access, resolution=fixed, cause_journal_id=journal_id)
        else:
            computation = read_computation(self.store, row[0])
            if (computation["input"] != access or computation["cause_journal_id"] != journal_id
                    or computation["owner_version"] != resolution["permissions"]["owner_version"]
                    or computation["function_pointer"] != "/spec/permissions" or computation["purpose"] != "permissions"
                    or computation["resolution"].get("backend_binding") != resolution["permissions"]["backend_binding"]
                    or computation["resolution"].get("backend_description") != resolution["permissions"]["backend_description"]):
                raise ValueError("Original permission computation has different scope or provenance.")
        self._receipt(journal_id, resolution, computation_id=computation["computation_id"])
        computation = run_computation(self.store, computation["computation_id"], backend=self.permission_backend)
        if computation["finished_at"] is None:
            return error_result("unconfirmed", "permissions_pending", "Original permission computation is still pending.")
        if computation.get("output") is not True or computation["error"] is not None:
            result = error_result("rejected", "permission_denied", "Evaluation permission was denied or failed.")
            result["error"]["details"] = {"computation_id": computation["computation_id"]}
            return result
        return None

    def dispatch(self, program_run_id, request):
        request = request_value(request, maximum=1024 * 1024)
        with _lock(self.store, self.evaluation_run_id, program_run_id, request["id"]):
            try:
                record, resolution, rejection = self._admit(program_run_id, request)
            except IdentityConflict:
                return {"id": request["id"], **error_result("rejected", "identity_conflict", "Original service identity differs.")}
            if rejection is not None:
                return {"id": request["id"], **rejection}
            if record["terminal"] is not None:
                return {"id": request["id"], **copy(record["terminal"])}
            journal_id = record["journal_id"]
            contracts = {name: {key: value[key] for key in ("params_schema", "result_schema")}
                         for name, value in resolution["services"].items()}
            result = service_error(request, contracts)
            if result is None:
                # Contract mismatch is not a method outcome. Refuse dispatch;
                # never freeze a false failure after a previous possible effect.
                self._current_contract(resolution)
                self._receipt(journal_id, resolution)
                try:
                    result = self._permission(program_run_id, record, resolution)
                except Exception:
                    result = error_result("unconfirmed", "permissions_unconfirmed", "Original permission evidence requires reconciliation.")
                if result is None:
                    if self._receipt(journal_id, resolution, dispatch=True) is None:
                        result = error_result("rejected", "activity_ended", "Fresh handler work cannot start after activity ends.")
                    else:
                        service = self.services[request["method"]]
                        try:
                            result = copy(validate_method_result(service.handler(self.store, journal_id, copy(request["params"]))))
                            if result["outcome"] == "ok":
                                service._result.validate(result["value"])
                        except Exception:
                            result = error_result("unconfirmed", "handler_unconfirmed", "The original service effect requires reconciliation.")
            saved = reconcile_request(self.store, journal_id, result)
            return {"id": request["id"], **copy(saved["terminal"] or saved["unconfirmed"])}

    def pump(self, host, submission_id, *, limit=50):
        bounded(limit, "limit", 1, 500)
        # Verify the host's exact bound start, not an actor ID supplied inside a
        # service's business arguments. This is trusted author-side integration.
        hosted = host.store.read(submission_id)
        start = hosted["request"]["input"]["start"]
        with database(self.store) as db:
            _, _, evaluation, resolution = self._scope(db, start["program_run_id"])
        if (start["role"] != "procedure" or start["evaluation"] != evaluation
                or start["options"] != evaluation["procedure_options"]
                or hosted["request"]["input"]["program"] != evaluation["procedure"]):
            raise ValueError("Procedure host is bound to another fixed Evaluation/start.")
        expected = {name: {key: value[key] for key in ("params_schema", "result_schema")}
                    for name, value in resolution["services"].items()}
        if hosted["request"]["input"]["services"] != expected:
            raise ValueError("Procedure host service schemas differ from admitted dispatch contracts.")
        replies = []
        for item in host.poll_requests(submission_id, limit=limit):
            reply = self.dispatch(start["program_run_id"], item["request"])
            host.reply(submission_id, reply)
            replies.append(reply)
        return replies
