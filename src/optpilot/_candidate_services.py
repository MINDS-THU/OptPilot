"""Journaled Candidate query/cancel/replay with fixed Evaluation permissions.

This trusted local gateway consumes already authenticated program messages. It
never sends Adapter requests or Candidate bytes: callers dispatch the returned
original Adapter journal, then advance again. Replay acknowledgements must come
from the bound Candidate provider after delivery, never a local send attempt.
The runner still supplies its create/single-world/direct-ProgramBinding preflight.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time

try:
    import fcntl
except ImportError:
    fcntl = None

from ._adapter_transport_contracts import validate_value
from ._candidate_delivery import authorized_program_input
from ._content_identity import request_digest
from ._evaluation_call_updates import reconcile_call_request
from ._evaluation_calls import _call_view, _get_call, _intent
from ._evaluation_computations import _admit_computation, _get_computation, _view as _computation_view
from ._evaluation_program_messages import (
    _append_program_message, _can_deliver_program, _has_measurement_started, _read_program_message,
)
from ._evaluation_records import _guard
from ._evaluation_requests import _accept_request, _read_request, _reconcile_request
from ._evaluation_store import IdentityConflict, fixed_definition, get_actor, get_run, json_copy, record_issue, text
from ._experiment_store import database, encode, transaction
from .definition_resources import freeze_file, verify_resource
from .definition_store import read_definition
from .function_runtime import FunctionRuntimeUnavailable, resolve_function_runtime, run_computation
from .sdk.protocol import error_result


FORMAT = "optpilot.candidate-services.v1"
_KEY = "candidate_service"
_SUPPORTED = {"query_call", "cancel_call", "resume"}
_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_RECEIPT_FIELDS = {"format", "contract_digest", "inbound_message_id", "permissions_computation_id",
                   "adapter_journal_id", "delivery_message_id", "resume", "suppressed", "local_cancellation"}


def _implementation(store):
    from . import _candidate_delivery, _continuous_observations, _evaluation_projections, _evaluation_sources
    from . import _evaluation_call_updates, _evaluation_program_messages
    from .sdk import candidate_protocol

    return {"gateway": freeze_file(store, Path(__file__)),
            **{name: freeze_file(store, Path(module.__file__)) for name, module in (
                ("delivery", _candidate_delivery), ("continuous_observations", _continuous_observations),
                ("projections", _evaluation_projections), ("sources", _evaluation_sources),
                ("call_updates", _evaluation_call_updates),
                ("program_messages", _evaluation_program_messages), ("protocol", candidate_protocol))}}


def candidate_service_resolution(store, *, evaluation_version, environment_version, permission_backend):
    """Freeze under admission resolution['candidate_services'] before effects."""
    evaluation = read_definition(store, evaluation_version, expected_kind="Evaluation")["document"]["spec"]
    if environment_version not in evaluation["environments"].values():
        raise ValueError("Candidate services require a fixed Evaluation Environment.")
    return {"format": FORMAT, "implementation": _implementation(store), "environment_version": environment_version,
            "permissions": {"owner_version": evaluation_version, "function": json_copy(evaluation["permissions"]),
                "backend_binding": json_copy(permission_backend.binding(store)),
                "backend_description": json_copy(permission_backend.describe())}}


def _identity(envelope):
    payload = envelope["payload"]
    method = payload["type"]
    if method == "submit_value":
        raise ValueError("submit_value belongs to the call admission gateway.")
    if method == "service_call":
        return encode([method, payload["service_id"]]), payload["service"], payload["arguments"]
    identity = envelope["message_id"] if method == "resume" else payload["query_id" if method == "query_call" else "cancel_id"]
    return encode([method, identity]), method, {key: value for key, value in payload.items() if key != "type"}


@contextmanager
def _lock(store, actor_id, identity):
    if fcntl is None:
        raise NotImplementedError("Candidate services currently require POSIX file locks.")
    folder = Path(store) / ".candidate-service-locks"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Candidate service locks require an ordinary private directory.")
    key = hashlib.sha256(encode([actor_id, identity]).encode()).hexdigest()
    descriptor = os.open(folder / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Original Candidate service is still processing.") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def _save(db, journal, receipt):
    db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
               (encode({**journal["progress"], _KEY: receipt}), journal["journal_id"]))


def _local_cancellation_observation(db, call):
    """Return the immutable, permission-proven local feedback trigger."""
    from ._evaluation_store import read_json

    matches = list(db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='candidate_service' "
        "AND json_extract(progress_json,'$.candidate_service.local_cancellation.call_id')=?", (call["call_id"],)))
    if len(matches) != 1 or _intent(db, call["call_id"]) is not None:
        raise ValueError("Local cancellation requires exactly one protected original proof and no Adapter intent.")
    journal = _read_request(db, matches[0][0])
    coordinator = db.execute("SELECT coordinator_id,last_position FROM evaluation_systems WHERE system_id=?", (call["system_id"],)).fetchone()
    gateway = CandidateServiceGateway(None, call["evaluation_run_id"], None, coordinator_id=coordinator["coordinator_id"])
    _, resolution = gateway._scope(db, call["actor_run_id"])
    receipt = gateway._receipt(db, journal, resolution)
    evidence = receipt["local_cancellation"]
    if (journal["actor_run_id"] != call["actor_run_id"] or journal["method"] != "cancel_call"
            or journal["params"]["call_id"] != call["call_id"] or receipt["adapter_journal_id"] is not None
            or set(evidence) != {"call_id", "journal_id", "permissions_computation_id", "previous_snapshot", "snapshot", "boundary"}
            or evidence["call_id"] != call["call_id"] or evidence["journal_id"] != journal["journal_id"]
            or evidence["permissions_computation_id"] != receipt["permissions_computation_id"]):
        raise ValueError("Local cancellation proof differs from the original call/service identity.")
    proof = db.execute("SELECT * FROM evaluation_computations WHERE computation_id=?", (receipt["permissions_computation_id"],)).fetchone()
    from ._evaluation_records import _boundary, _snapshot
    _snapshot(evidence["previous_snapshot"])
    _snapshot(evidence["snapshot"])
    _boundary(evidence["boundary"])
    if (proof is None or proof["purpose"] != "permissions" or proof["owner_version"] != resolution["permissions"]["owner_version"]
            or proof["function_pointer"] != "/spec/permissions" or proof["cause_journal_id"] != journal["journal_id"]
            or proof["cause_key"] != "candidate-service:" + journal["journal_id"] + ":permissions"
            or proof["finished_at"] is None or proof["error_json"] is not None or proof["output_blob"] is None
            or read_json(db, proof["output_blob"]) is not True
            or encode(read_json(db, proof["input_blob"])) != encode(gateway._access(db, journal, resolution))
            or evidence["previous_snapshot"]["status"] != "submitted"
            or evidence["previous_snapshot"]["call_id"] != call["call_id"]
            or evidence["snapshot"] != {"call_id": call["call_id"], "status": "cancelled", "uncertainty": False,
                                        "uncertain_about": [], "result_status": "unavailable"}
            or encode(evidence["snapshot"]) != call["state_json"]
            or evidence["boundary"]["system_time"] is not None
            or evidence["boundary"]["position"] > coordinator["last_position"]
            or evidence["boundary"]["wall_time"] != call["updated_at"]
            or evidence["boundary"]["wall_time"] < max(call["created_at"], journal["accepted_at"], proof["finished_at"])):
        raise ValueError("Local cancellation snapshot lacks its exact successful permission and coordinator cut.")
    return {**evidence, "valid": True, "issue_ids": []}


def _candidate_permission_measurement_ids(db, row):
    """Verify exact service ownership before attaching FunctionRef execution use."""
    from ._evaluation_store import read_json

    journal = _read_request(db, row["cause_journal_id"])
    if journal["method"] in ("query_call", "cancel_call"):
        call = _get_call(db, journal["params"]["call_id"])
        coordinator = db.execute("SELECT coordinator_id FROM evaluation_systems WHERE system_id=?", (call["system_id"],)).fetchone()[0]
    else:
        coordinator = "actor-wide-permission"
    gateway = CandidateServiceGateway(None, row["evaluation_run_id"], None, coordinator_id=coordinator)
    _, resolution = gateway._scope(db, journal["actor_run_id"])
    receipt = gateway._receipt(db, journal, resolution)
    fixed = json.loads(row["resolution_json"])
    if (journal["method"] not in _SUPPORTED or row["purpose"] != "permissions"
            or row["owner_version"] != resolution["permissions"]["owner_version"]
            or row["function_pointer"] != "/spec/permissions"
            or row["cause_key"] != "candidate-service:" + journal["journal_id"] + ":permissions"
            or receipt["permissions_computation_id"] != row["computation_id"]
            or encode(read_json(db, row["input_blob"])) != encode(gateway._access(db, journal, resolution))
            or any(fixed.get(key) != resolution["permissions"][key] for key in ("backend_binding", "backend_description"))):
        raise ValueError("Candidate service computation differs from its fixed permission ownership/input.")
    return [] if journal["method"] == "resume" else [gateway._owned_call(db, journal, resolution)["measurement_id"]]


class CandidateServiceGateway:
    """Single-coordinator service state machine; return values are trusted views.

    ``advance`` returns a pending ``adapter_journal_id`` only after permissions
    and immutable native intent commit. The coordinator uses its fixed transport
    to dispatch that exact journal. It must apply ``authorized_program_input``
    before sending any returned delivery, including frozen terminal retries.
    """

    def __init__(self, store, evaluation_run_id, permission_backend, *, coordinator_id):
        self.store, self.run_id, self.permission_backend = store, evaluation_run_id, permission_backend
        self.coordinator_id = text(coordinator_id, "coordinator_id")

    def _scope(self, db, actor_id):
        run, actor = get_run(db, self.run_id), get_actor(db, actor_id)
        if (run["admitted_at"] is None or actor["evaluation_run_id"] != self.run_id
                or actor["role"] != "candidate" or actor["managed"]):
            raise ValueError("Candidate services require this Evaluation's actual ProgramBinding actor.")
        candidate = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (actor["candidate_run_id"],)).fetchone()
        if (candidate is None or candidate["evaluation_run_id"] != self.run_id
                or actor["participant"] != candidate["participant"]
                or actor["definition_version"] != candidate["candidate_version"]):
            raise ValueError("Only the original Candidate participant may use this gateway.")
        from .evaluation_ledger import _candidate_definition

        definition = _candidate_definition(db, run, actor["participant"], candidate["candidate_version"])["spec"]
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        selected = next(( (index, item) for index, item in enumerate(definition["implementations"])
                         if item["task"] == candidate["task_version"]), None)
        binding = None if selected is None else selected[1]["bindings"].get(actor["binding"])
        pointer = None if selected is None else f"/spec/implementations/{selected[0]}/bindings/" + actor["binding"].replace("~", "~0").replace("/", "~1")
        if (binding is None or binding["kind"] != "program" or actor["definition_pointer"] != pointer
                or encode(binding["options"]) != actor["options_json"]):
            raise ValueError("Candidate service identity differs from the original ProgramBinding.")
        resolution = json.loads(run["resolution_json"]).get("candidate_services")
        if (type(resolution) is not dict or set(resolution) != {"format", "implementation", "environment_version", "permissions"}
                or resolution["format"] != FORMAT or resolution["environment_version"] not in evaluation["environments"].values()
                or resolution["permissions"].get("owner_version") != run["evaluation_version"]
                or resolution["permissions"].get("function") != evaluation["permissions"]):
            raise ValueError("Candidate service resolution was not fixed at Evaluation admission.")
        for resource in resolution["implementation"].values():
            verify_resource(db, resource)
        return actor, resolution

    def _receipt(self, db, journal, resolution):
        receipt = journal["progress"].get(_KEY)
        if (type(receipt) is not dict or set(receipt) != _RECEIPT_FIELDS or receipt["format"] != FORMAT
                or receipt["contract_digest"] != request_digest(resolution)):
            raise ValueError("Original Candidate service lacks its fixed protected receipt.")
        original = _read_program_message(db, journal["actor_run_id"], "inbound", receipt["inbound_message_id"])
        identity, method, params = _identity(original["envelope"])
        if (journal["channel"] != "candidate_service" or journal["scope_id"] != journal["actor_run_id"]
                or journal["evaluation_run_id"] != self.run_id or journal["request_id"] != identity
                or journal["method"] != method or encode(journal["params"]) != encode(params)
                or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))):
            raise ValueError("Candidate service journal differs from its original authenticated envelope.")
        return json_copy(receipt)

    def _view(self, db, journal, resolution):
        receipt = self._receipt(db, journal, resolution)
        delivery = None if receipt["delivery_message_id"] is None else _read_program_message(
            db, journal["actor_run_id"], "outbound", receipt["delivery_message_id"])
        return {"journal_id": journal["journal_id"], "terminal": journal["terminal"], "unconfirmed": journal["unconfirmed"],
                "adapter_journal_id": receipt["adapter_journal_id"], "delivery": delivery,
                "resume": receipt["resume"], "suppressed": receipt["suppressed"]}

    def read(self, journal_id):
        with database(self.store) as db:
            db.execute("BEGIN")
            journal = _read_request(db, journal_id)
            _, resolution = self._scope(db, journal["actor_run_id"])
            return self._view(db, journal, resolution)

    def _admit(self, actor_id, message_id):
        conflict = None
        with database(self.store) as db, transaction(db):
            _, resolution = self._scope(db, actor_id)
            inbound = _read_program_message(db, actor_id, "inbound", message_id)
            identity, method, params = _identity(inbound["envelope"])
            existing = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='candidate_service' AND scope_id=? AND request_id=?",
                                  (actor_id, identity)).fetchone()
            journal, conflict = _accept_request(db, channel="candidate_service", scope_id=actor_id, request_id=identity,
                method=method, params=params, evaluation_run_id=self.run_id, actor_run_id=actor_id)
            if conflict is None and existing is None:
                _save(db, journal, {"format": FORMAT, "contract_digest": request_digest(resolution), "inbound_message_id": message_id,
                    "permissions_computation_id": None, "adapter_journal_id": None, "delivery_message_id": None,
                    "resume": None, "suppressed": False, "local_cancellation": None})
            elif conflict is None:
                try:
                    self._receipt(db, journal, resolution)
                except ValueError as error:
                    issue = record_issue(db, "candidate_service_identity_conflict", {"journal_id": journal["journal_id"],
                        "message_id": message_id, "reason": str(error)}, evaluation_run_id=self.run_id)
                    conflict = IdentityConflict(str(error), issue_id=issue)
            result = _read_request(db, journal["journal_id"])
        if conflict is not None:
            raise conflict
        return result, resolution

    def _owned_call(self, db, journal, resolution):
        actor, _ = self._scope(db, journal["actor_run_id"])
        call = _get_call(db, journal["params"]["call_id"])
        if (call["actor_run_id"] != actor["run_id"] or call["evaluation_run_id"] != self.run_id
                or call["environment_version"] != resolution["environment_version"]
                or not _has_measurement_started(db, actor["run_id"], call["measurement_id"])):
            raise ValueError("Call is not owned by this joined Candidate actor and Environment.")
        _guard(db, self.coordinator_id, call["system_id"])
        return call

    def _access(self, db, journal, resolution):
        actor, _ = self._scope(db, journal["actor_run_id"])
        principal = {"role": "candidate", "run_id": actor["run_id"], "participant": actor["participant"], "binding": actor["binding"]}
        if journal["method"] in ("query_call", "cancel_call"):
            principal["measurement_id"] = self._owned_call(db, journal, resolution)["measurement_id"]
        return {"principal": principal, "service": journal["method"], "arguments": json_copy(journal["params"])}

    def _current_contract(self, resolution):
        current = {**resolution, "implementation": _implementation(self.store)}
        if self.permission_backend is not None:
            current["permissions"] = {**resolution["permissions"], "backend_binding": self.permission_backend.binding(self.store),
                                      "backend_description": self.permission_backend.describe()}
        if encode(current) != encode(resolution):
            raise ValueError("Candidate gateway or permission backend differs from frozen admission.")

    def _permission(self, journal, resolution):
        cause = "candidate-service:" + journal["journal_id"] + ":permissions"
        with database(self.store) as db:
            access = self._access(db, journal, resolution)
            row = db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                             (self.run_id, cause)).fetchone()
        if row is None:
            fixed = resolve_function_runtime(self.store, self.run_id, owner_version=resolution["permissions"]["owner_version"],
                function_pointer="/spec/permissions", input=access, grants=[], backend=self.permission_backend)
            if any(fixed[key] != resolution["permissions"][key] for key in ("backend_binding", "backend_description")):
                raise ValueError("Candidate permission computation differs from admitted backend.")
        conflict = None
        with database(self.store) as db, transaction(db):
            saved = _read_request(db, journal["journal_id"])
            receipt = self._receipt(db, saved, resolution)
            if row is None:
                computation, conflict = _admit_computation(db, self.run_id, purpose="permissions",
                    owner_version=resolution["permissions"]["owner_version"], function_pointer="/spec/permissions",
                    cause_key=cause, input=access, resolution=fixed, cause_journal_id=journal["journal_id"])
            else:
                computation = _computation_view(db, _get_computation(db, row[0]))
                if (encode(computation["input"]) != encode(access) or computation["purpose"] != "permissions"
                        or computation["cause_journal_id"] != journal["journal_id"]
                        or computation["owner_version"] != resolution["permissions"]["owner_version"]
                        or computation["function_pointer"] != "/spec/permissions"
                        or any(computation["resolution"].get(key) != resolution["permissions"][key] for key in ("backend_binding", "backend_description"))):
                    raise ValueError("Saved Candidate permission computation has different ownership or input.")
            if conflict is None:
                if receipt["permissions_computation_id"] not in (None, computation["computation_id"]):
                    raise ValueError("Permission proof cannot be replaced.")
                # Generic cleanup can start this computation as soon as it is
                # visible, so commit its protected parent link in the same cut.
                receipt["permissions_computation_id"] = computation["computation_id"]
                _save(db, saved, receipt)
        if conflict is not None:
            raise conflict
        computation = run_computation(self.store, computation["computation_id"], backend=self.permission_backend)
        if computation["finished_at"] is None:
            return None
        return computation.get("output") is True and computation["error"] is None

    def _finish(self, journal_id, resolution, *, payload=None, error=None, failure=None):
        conflict = None
        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            receipt = self._receipt(db, journal, resolution)
            if journal["terminal"] is not None:
                return self._view(db, journal, resolution)
            if error is not None:
                payload = {"type": "interface_error", "related_message_id": receipt["inbound_message_id"], "code": error}
            elif failure is not None:
                # The existing Candidate wire has no backend-failure outcome.
                # Unsupported means this request could not be fulfilled by this
                # runtime; its actual failure/diagnostic stays in the journal.
                payload = {"type": "interface_error", "related_message_id": receipt["inbound_message_id"], "code": "unsupported"}
            timestamp = time.time()
            if payload is not None and _can_deliver_program(db, journal["actor_run_id"]):
                identity = "candidate-service-response:" + journal_id
                _, conflict = _append_program_message(db, journal["actor_run_id"], identity, payload, at=timestamp)
                if conflict is None:
                    receipt["delivery_message_id"] = identity
            elif payload is not None:
                receipt["suppressed"] = True
            if conflict is None:
                result = {"outcome": "ok", "value": payload} if error is None else error_result(
                    "unsupported" if error == "unsupported" else "rejected", error, "Candidate service was not authorized or supported.")
                if failure is not None:
                    result = error_result("failed", "adapter_service_failed", "Original Adapter service has no usable confirmed result.")
                    result["error"]["details"] = json_copy(failure)
                _, conflict = _reconcile_request(db, journal_id, result, at=timestamp)
                if conflict is None:
                    _save(db, journal, receipt)
            result = self._view(db, _read_request(db, journal_id), resolution)
        if conflict is not None:
            raise conflict
        return result

    def _pending(self, journal_id, resolution):
        with database(self.store) as db, transaction(db):
            _reconcile_request(db, journal_id, error_result("unconfirmed", "candidate_service_pending",
                "Original permission, Adapter outcome or replay remains pending."))
            return self._view(db, _read_request(db, journal_id), resolution)

    def _failed_native(self, journal_id, resolution, native, reason):
        """A fixed failed child cannot become pending again or invent an ack."""
        return self._finish(journal_id, resolution, failure={"adapter_journal_id": native["journal_id"],
            "method": native["method"], "result_digest": request_digest(native["terminal"]), "reason": reason,
            "adapter_error": native["terminal"].get("error")})

    def _native(self, journal_id, resolution):
        conflict = None
        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            receipt = self._receipt(db, journal, resolution)
            call = self._owned_call(db, journal, resolution)
            method = "inspect_call" if journal["method"] == "query_call" else "cancel_call"
            params = {"connection_id": call["connection_id"], "call_id": call["call_id"]}
            if method == "cancel_call":
                params["cancel_id"] = "candidate-cancel:" + journal_id
            existing = receipt["adapter_journal_id"]
            if existing is None and not _can_deliver_program(db, journal["actor_run_id"]):
                return None
            child, conflict = _accept_request(db, channel="adapter", scope_id="", request_id="candidate-service:" + journal_id + ":adapter",
                method=method, params=params, evaluation_run_id=self.run_id, environment_version=call["environment_version"],
                connection_id=call["connection_id"], actor_run_id=journal["actor_run_id"], parent_journal_id=journal_id, step_key="adapter")
            if conflict is None:
                if existing not in (None, child["journal_id"]):
                    raise ValueError("Original native Candidate service intent cannot be replaced.")
                receipt["adapter_journal_id"] = child["journal_id"]
                _save(db, journal, receipt)
        if conflict is not None:
            raise conflict
        return child

    def _cancel_local(self, journal_id, resolution):
        """Commit proven pre-dispatch cancellation and its feedback cut together."""
        from ._evaluation_calls import _time

        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            receipt = self._receipt(db, journal, resolution)
            call = self._owned_call(db, journal, resolution)
            if receipt["local_cancellation"] is not None:
                return True
            if _intent(db, call["call_id"]) is not None:
                return False
            if not _can_deliver_program(db, journal["actor_run_id"]):
                return False
            previous = _call_view(db, call)["state"]
            if previous["status"] != "submitted":
                return False
            proof = db.execute("SELECT * FROM evaluation_computations WHERE computation_id=?",
                               (receipt["permissions_computation_id"],)).fetchone()
            if proof is None:
                raise ValueError("Local cancellation requires its original permission proof.")
            from ._evaluation_store import read_json
            access = self._access(db, journal, resolution)
            if (proof["purpose"] != "permissions" or proof["owner_version"] != resolution["permissions"]["owner_version"]
                    or proof["function_pointer"] != "/spec/permissions" or proof["cause_journal_id"] != journal_id
                    or proof["cause_key"] != "candidate-service:" + journal_id + ":permissions"
                    or proof["finished_at"] is None or proof["error_json"] is not None
                    or proof["output_blob"] is None or read_json(db, proof["output_blob"]) is not True
                    or encode(read_json(db, proof["input_blob"])) != encode(access)):
                raise ValueError("Local cancellation lacks an exact successful permission computation.")
            timestamp = time.time()
            _time(db, call, timestamp)
            if timestamp < proof["finished_at"]:
                raise ValueError("Cancellation cannot precede its permission result.")
            system = db.execute("SELECT last_position,boundary_json FROM evaluation_systems WHERE system_id=?", (call["system_id"],)).fetchone()
            if timestamp < json.loads(system["boundary_json"])["wall_time"]:
                raise ValueError("Cancellation cannot precede known coordinator history.")
            snapshot = {"call_id": call["call_id"], "status": "cancelled", "uncertainty": False,
                        "uncertain_about": [], "result_status": "unavailable"}
            receipt["local_cancellation"] = {"call_id": call["call_id"], "journal_id": journal_id,
                "permissions_computation_id": proof["computation_id"], "previous_snapshot": previous, "snapshot": snapshot,
                "boundary": {"position": system["last_position"], "wall_time": timestamp, "system_time": None}}
            db.execute("UPDATE evaluation_calls SET state_json=?,updated_at=? WHERE call_id=?", (encode(snapshot), timestamp, call["call_id"]))
            _save(db, journal, receipt)
            return True

    def advance(self, actor_id, inbound_message_id):
        """Advance one saved request; no Adapter/native delivery callback occurs."""
        with database(self.store) as db:
            envelope = _read_program_message(db, actor_id, "inbound", inbound_message_id)["envelope"]
        identity, _, _ = _identity(envelope)
        with _lock(self.store, actor_id, identity):
            journal, resolution = self._admit(actor_id, inbound_message_id)
            if journal["terminal"] is not None:
                return self.read(journal["journal_id"])
            journal_id = journal["journal_id"]
            if journal["method"] not in _SUPPORTED:
                return self._finish(journal_id, resolution, error="unsupported")
            with database(self.store) as db:
                receipt = self._receipt(db, journal, resolution)
                active = _can_deliver_program(db, actor_id)
                try:
                    self._access(db, journal, resolution)
                except ValueError:
                    invalid = True
                else:
                    invalid = False
            if invalid:
                return self._finish(journal_id, resolution, error="forbidden")
            if receipt["local_cancellation"] is not None:
                with database(self.store) as db:
                    _local_cancellation_observation(db, self._owned_call(db, journal, resolution))
                return self._finish(journal_id, resolution, payload={"type": "cancel_received", **journal["params"], "accepted": True})
            if not active and receipt["adapter_journal_id"] is None:
                return self._finish(journal_id, resolution, error="forbidden")
            self._current_contract(resolution)
            try:
                allowed = self._permission(journal, resolution)
            except (OSError, TimeoutError, AttributeError, FunctionRuntimeUnavailable):
                return self._pending(journal_id, resolution)
            if allowed is None:
                return self._pending(journal_id, resolution)
            if not allowed:
                return self._finish(journal_id, resolution, error="forbidden")
            if journal["method"] == "resume":
                return self._start_replay(journal_id, resolution)
            with database(self.store) as db:
                call = self._owned_call(db, journal, resolution)
                state = _call_view(db, call)["state"]
                intent = _intent(db, call["call_id"])
                connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (call["connection_id"],)).fetchone()
            if journal["method"] == "cancel_call" and intent is None and state["status"] == "submitted":
                if self._cancel_local(journal_id, resolution):
                    return self._finish(journal_id, resolution, payload={"type": "cancel_received", **journal["params"], "accepted": True})
                # The call can cross native preparation while permission runs.
                # Re-read the committed winner before deciding the remote path.
                with database(self.store) as db:
                    call = self._owned_call(db, journal, resolution)
                    state = _call_view(db, call)["state"]
                    intent = _intent(db, call["call_id"])
                if intent is None and state["status"] == "submitted":
                    return self._finish(journal_id, resolution, error="forbidden")
            settled = state["status"] in _TERMINAL and not state["uncertainty"] and state["result_status"] != "pending"
            saved = self.read(journal_id)
            needs_native = saved["adapter_journal_id"] is not None or (intent is not None and not settled)
            with database(self.store) as db:
                latest = _read_request(db, journal_id)
                accepted = self._receipt(db, latest, resolution)["local_cancellation"] is not None
            if needs_native:
                if saved["adapter_journal_id"] is None and (connection["disconnected_at"] is not None or
                        (journal["method"] == "cancel_call" and not json.loads(connection["adapter_description_json"])["cancel_call"])):
                    return self._finish(journal_id, resolution, error="unsupported")
                native = self._native(journal_id, resolution)
                if native is None:
                    return self._finish(journal_id, resolution, error="forbidden")
                response = native["terminal"] or native["unconfirmed"]
                if response is not None:
                    reconcile_call_request(self.store, call["call_id"], adapter_journal_id=native["journal_id"], coordinator_id=self.coordinator_id)
                if native["terminal"] is None:
                    return self._pending(journal_id, resolution)
                if "value" not in response:
                    if response["outcome"] in ("rejected", "unsupported"):
                        return self._finish(journal_id, resolution, error="unsupported" if response["outcome"] == "unsupported" else "forbidden")
                    return self._failed_native(journal_id, resolution, native, "Terminal Adapter method supplied no confirmed value.")
                try:
                    validate_value(native["method"], response["value"], native["params"])
                    observed = response["value"]["snapshot"] if native["method"] == "cancel_call" else response["value"]
                    if observed["call_id"] != call["call_id"]:
                        raise ValueError("Native response identifies another call.")
                except ValueError as error:
                    return self._failed_native(journal_id, resolution, native, "Malformed terminal Adapter value: " + str(error))
                if native["method"] == "cancel_call":
                    accepted = response["value"]["accepted"]
                with database(self.store) as db:
                    state = _call_view(db, self._owned_call(db, journal, resolution))["state"]
            if journal["method"] == "query_call":
                payload = {"type": "call_query", **journal["params"],
                           **{key: state[key] for key in ("status", "uncertainty", "result_status")}}
            else:
                payload = {"type": "cancel_received", **journal["params"], "accepted": accepted}
            return self._finish(journal_id, resolution, payload=payload)

    def _start_replay(self, journal_id, resolution):
        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            receipt = self._receipt(db, journal, resolution)
            if receipt["resume"] is None:
                maximum = db.execute("SELECT COALESCE(MAX(sequence),0) FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound'",
                                     (journal["actor_run_id"],)).fetchone()[0]
                # Arbitrarily large JSON integers are valid resume cursors. Never
                # bind them to SQLite's signed integer range.
                receipt["resume"] = {"upper_sequence": maximum, "cursor": min(journal["params"]["after_sequence"], maximum), "receipts": []}
                _save(db, journal, receipt)
            done = receipt["resume"]["cursor"] == receipt["resume"]["upper_sequence"]
        return self._finish(journal_id, resolution) if done else self._pending(journal_id, resolution)

    def replay_page(self, journal_id, *, limit=100):
        """Read a fixed replay page; recheck each envelope immediately before send.

        None envelopes are currently excluded, not delivery acknowledgements.
        Call ack_replay with no receipt to recheck that decision atomically.
        Only the exact private replay attempt's durable phase=sent receipt
        confirms its complete pipe write; queued/sending/unconfirmed leave it
        pending. A previously authorized queued attempt may still be written
        after later filtering. Its actual state remains in the provider journal.
        """
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Replay limit must be an integer from 1 to 1000.")
        with database(self.store) as db:
            journal = _read_request(db, journal_id)
            _, resolution = self._scope(db, journal["actor_run_id"])
            receipt = self._receipt(db, journal, resolution)
            replay = receipt["resume"]
            if journal["method"] != "resume" or replay is None:
                raise ValueError("Replay requires an originally authorized frozen resume range.")
            rows = list(db.execute("SELECT message_id,sequence FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' AND sequence>? AND sequence<=? ORDER BY sequence LIMIT ?",
                                  (journal["actor_run_id"], replay["cursor"], replay["upper_sequence"], limit)))
        return [{"message_id": row["message_id"], "sequence": row["sequence"],
                 "replay_id": request_digest(["candidate-resume-v1", journal_id, row["message_id"]]),
                 "envelope": authorized_program_input(self.store, journal["actor_run_id"], row["message_id"])} for row in rows]

    def ack_replay(self, journal_id, sequence, *, delivery_receipt=None):
        """Record a trusted provider's sent receipt, or current authority filtering.

        The caller must obtain the receipt from the exact bound Candidate runtime.
        Sent confirms that replay attempt's complete pipe write, not Candidate
        consumption. Filtered records Core's current gate decision and stops its
        replay wait; it neither retracts previously accepted bytes nor proves an
        earlier queued attempt was never sent. This is a trusted internal API.
        A crash after send and before ack reuses the original replay attempt.
        """
        if type(sequence) is not int or sequence < 1:
            raise ValueError("Replay acknowledgement sequence must be positive.")
        with database(self.store) as db:
            journal = _read_request(db, journal_id)
        with _lock(self.store, journal["actor_run_id"], journal["request_id"]):
            with database(self.store) as db, transaction(db):
                journal = _read_request(db, journal_id)
                _, resolution = self._scope(db, journal["actor_run_id"])
                receipt = self._receipt(db, journal, resolution)
                replay = receipt["resume"]
                if journal["method"] != "resume" or replay is None:
                    raise ValueError("No authorized resume range exists.")
                if sequence <= replay["cursor"]:
                    return self._view(db, journal, resolution)
                if sequence != replay["cursor"] + 1 or sequence > replay["upper_sequence"]:
                    raise ValueError("Replay acknowledgements must extend the original contiguous range.")
                row = db.execute("SELECT message_id FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' AND sequence=?",
                                 (journal["actor_run_id"], sequence)).fetchone()
                if row is None:
                    raise ValueError("Original replay envelope is missing.")
                if delivery_receipt is not None:
                    replay_id = request_digest(["candidate-resume-v1", journal_id, row["message_id"]])
                    if (type(delivery_receipt) is not dict or set(delivery_receipt) != {"replay_id", "message_id", "sequence", "phase"}
                            or delivery_receipt["replay_id"] != replay_id
                            or delivery_receipt["message_id"] != row["message_id"] or type(delivery_receipt["sequence"]) is not int
                            or delivery_receipt["sequence"] != sequence):
                        raise ValueError("Delivery receipt identifies another original envelope.")
                    if delivery_receipt["phase"] not in ("queued", "sending", "sent", "unconfirmed"):
                        raise ValueError("Unknown Candidate delivery receipt phase.")
                    if delivery_receipt["phase"] != "sent":
                        return self._view(db, journal, resolution)
                    phase = "sent"
                else:
                    if authorized_program_input(self.store, journal["actor_run_id"], row["message_id"]) is not None:
                        raise ValueError("An authorized replay requires a confirmed provider receipt.")
                    phase = "filtered"
                replay["cursor"] = sequence
                replay["receipts"].append({"replay_id": request_digest(["candidate-resume-v1", journal_id, row["message_id"]]),
                    "message_id": row["message_id"], "sequence": sequence, "phase": phase, "at": time.time()})
                _save(db, journal, receipt)
                done = sequence == replay["upper_sequence"]
            return self._finish(journal_id, resolution) if done else self.read(journal_id)


__all__ = ["CandidateServiceGateway", "candidate_service_resolution"]
