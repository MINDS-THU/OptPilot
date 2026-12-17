"""Private synchronous driver for one registered owner and its sole peer.

The lifetime driver lock never blocks registration. Short locks serialize only
original join/close intents; provider calls and native polls happen outside them.
Pausing releases transports without fabricating cancellation or cleanup evidence.
Only the builtin, reviewed resolver supplies providers to the existing runner.
"""

from contextlib import contextmanager, ExitStack
import math
from pathlib import Path
import time

from . import local_evaluation as local
from . import local_shared_evaluation as registration
from . import _local_shared_registration as storage
from ._batch_services import _pending
from ._evaluation_executions import read_execution
from ._experiment_store import read_database
from ._interaction_coordinator import InteractionCoordinator
from ._interaction_runner import InteractionEvaluationRunner
from ._interaction_services import InteractionProcedureServices
from .evaluation_ledger import allocate_evaluation, reject_evaluation
from .sdk.protocol import error_result


_CANCEL_FORMAT = "optpilot.local-shared-cancel.v1"
_START_FORMAT = "optpilot.local-shared-startup.v1"
_DRIVER_FORMAT = "optpilot.local-shared-driver.v1"


def _terminal(run):
    return run is not None and (run["sealed_at"] is not None or run["launch_rejected_at"] is not None)


def _read_run(group, intent):
    with storage.read_database(group["store"]) as db:
        return local._run_snapshot(db, intent["member"])


def _member(directory, role):
    return local._read_json(directory / (role + ".json"))


def _driver_path(directory, *, create=False):
    target = storage.path(directory / "driver")
    return local._directory(target, create=create) if create or target.exists() else target


class _Gate:
    def __init__(self, store, state_dir, group_id):
        self.store, self.directory, self.registry = storage.scope(store, state_dir, group_id)
        self.group_id = group_id
        self.group = registration._read_group(self.store, self.directory, self.registry, group_id)
        registration._committed_group(self.group, self.directory)

    def read(self):
        group = registration._read_group(self.store, self.directory, self.registry, self.group_id)
        if not storage.same(group, self.group):
            raise ValueError("Shared group changed from the original driver identity.")
        registration._committed_group(group, self.directory)
        return group

    @contextmanager
    def locked(self):
        deadline = time.monotonic() + 5
        while True:
            acquired = ExitStack()
            try:
                acquired.enter_context(registration._locks(self.registry, self.directory))
                break
            except ValueError as error:
                acquired.close()
                if str(error) != "This Evaluation controller is already active." or time.monotonic() >= deadline:
                    raise
                time.sleep(.02)
            except BaseException:
                acquired.close()
                raise
        with acquired:
            self.read()
            yield

    def committed(self, role):
        intent = _member(self.directory, role)
        if intent is not None:
            registration._member_state(self.group, self.directory, role, required=True)
        return intent

    def peer_active(self):
        # A prepared intent alone has no connection or execution rights.
        peer = self.committed("peer")
        return peer is not None and not _terminal(_read_run(self.group, peer))

    def close_blocked(self, connection_id):
        if self.peer_active():
            return True
        with read_database(self.store) as db:
            return db.execute("SELECT 1 FROM evaluation_connections peer JOIN evaluation_connections owner "
                "ON peer.system_id=owner.system_id WHERE owner.connection_id=? "
                "AND peer.connection_id<>owner.connection_id AND peer.disconnected_at IS NULL LIMIT 1",
                (connection_id,)).fetchone() is not None


def _cancel_path(directory, role):
    return _driver_path(directory) / (("group" if role is None else role) + "-cancel.json")


def _read_cancel(group, directory, role):
    value = local._read_json(_cancel_path(directory, role))
    if value is None:
        return None
    storage.shape(value, ("format", "registration_id", "role", "member_id", "requested_at", "settled_at"), "shared cancellation")
    intent = None if role is None else _member(directory, role)
    if (value["format"] != _CANCEL_FORMAT or value["registration_id"] != group["registration_id"]
            or value["role"] != role or value["member_id"] != (None if intent is None else intent["member_id"])):
        raise ValueError("Shared cancellation differs from the original registered member.")
    local._text(value["requested_at"], "cancel requested_at", 64)
    if value["settled_at"] is not None:
        local._text(value["settled_at"], "cancel settled_at", 64)
    return value


def _cancel_requested(group, directory, role):
    return _read_cancel(group, directory, None) is not None or _read_cancel(group, directory, role) is not None


def _startup(group, directory, intent):
    path = _driver_path(directory) / (intent["role"] + "-startup.json")
    value = local._read_json(path)
    if value is None:
        run = _read_run(group, intent)
        controller_state = storage.path(Path(intent["member"]["state_dir"]) / "controller-state")
        if (run is not None and run["admitted_at"] is not None) or controller_state.exists():
            raise ValueError("Original shared startup intent is missing after possible provider effects.")
        return None
    storage.shape(value, ("format", "registration_id", "member_id", "run_id", "review_id", "started_at"), "shared startup intent")
    expected = {"format": _START_FORMAT, "registration_id": group["registration_id"],
        "member_id": intent["member_id"], "run_id": intent["member"]["run_id"],
        "review_id": intent["member"]["review"]["review_id"]}
    if any(not storage.same(value[key], item) for key, item in expected.items()):
        raise ValueError("Shared startup differs from its original member or review.")
    local._text(value["started_at"], "startup started_at", 64)
    if _read_run(group, intent) is None:
        raise ValueError("Original shared startup run is missing; it cannot be reallocated.")
    return value


def _write_startup(group, directory, intent):
    if _startup(group, directory, intent) is None:
        local._write_json(_driver_path(directory, create=True), intent["role"] + "-startup.json",
            {"format": _START_FORMAT, "registration_id": group["registration_id"], "member_id": intent["member_id"],
             "run_id": intent["member"]["run_id"], "review_id": intent["member"]["review"]["review_id"],
             "started_at": local._now()}, exclusive=True)


def _settle_cancels(gate):
    with gate.locked():
        for role in ("peer", "owner", None):
            value = _read_cancel(gate.group, gate.directory, role)
            if value is None or value["settled_at"] is not None:
                continue
            members = [gate.committed(item) for item in (("owner", "peer") if role is None else (role,))]
            if all(intent is None or _terminal(_read_run(gate.group, intent)) for intent in members):
                local._write_json(_driver_path(gate.directory), _cancel_path(gate.directory, role).name,
                    {**value, "settled_at": local._now()})


def request_shared_cancel(store, *, state_dir, group_id, role=None):
    """Save exact member/group intent; success does not assert native termination."""
    if role not in (None, "owner", "peer"):
        raise ValueError("Shared cancellation selects owner, peer or the whole group.")
    gate = _Gate(store, state_dir, group_id)
    with gate.locked():
        intent = None if role is None else gate.committed(role)
        if role is not None and intent is None:
            raise ValueError("Only a committed member can be cancelled.")
        current = _read_cancel(gate.group, gate.directory, role)
        if current is None:
            local._write_json(_driver_path(gate.directory, create=True), _cancel_path(gate.directory, role).name,
                {"format": _CANCEL_FORMAT, "registration_id": gate.group["registration_id"], "role": role,
                 "member_id": None if intent is None else intent["member_id"], "requested_at": local._now(),
                 "settled_at": None}, exclusive=True)
    _settle_cancels(gate)
    return shared_driver_status(store, state_dir=state_dir, group_id=group_id)


def shared_driver_status(store, *, state_dir, group_id):
    """Read saved facts without creating files, repairing identity or inspecting providers."""
    gate = _Gate(store, state_dir, group_id)
    directory = _driver_path(gate.directory)
    controller = local._read_json(directory / "controller.json")
    if controller is not None:
        storage.shape(controller, ("format", "registration_id", "last_started_at", "last_stopped_at", "last_error"), "shared driver state")
        if controller["format"] != _DRIVER_FORMAT or controller["registration_id"] != gate.group["registration_id"]:
            raise ValueError("Shared driver state belongs to another registration.")
        for field in ("last_started_at", "last_stopped_at", "last_error"):
            value = controller[field]
            if value is not None and (not isinstance(value, str) or len(value) > local._MAX_ERROR):
                raise ValueError("Shared driver state has an invalid bounded field.")
    members = {}
    for role in ("owner", "peer"):
        intent = gate.committed(role)
        if intent is not None:
            members[role] = {"member_id": intent["member_id"], "run_id": intent["member"]["run_id"],
                "startup": _startup(gate.group, gate.directory, intent), "evaluation": _read_run(gate.group, intent),
                "cancel": _read_cancel(gate.group, gate.directory, role)}
    return {"status": "shared_driver", "group_id": group_id, "registration_id": gate.group["registration_id"],
        "controller": {"active": local._active(directory), **({} if controller is None else controller)},
        "cancel": _read_cancel(gate.group, gate.directory, None), "members": members}


class _WaitForPeer(ValueError):
    pass


class _Coordinator(InteractionCoordinator):
    def __init__(self, *args, gate, intent, **kwargs):
        self._group_gate, self._member_intent = gate, intent
        super().__init__(*args, **kwargs)

    def adapter_request(self, method, params, **kwargs):
        if method not in ("open", "close"):
            return super().adapter_request(method, params, **kwargs)
        gate, intent = self._group_gate, self._member_intent
        identity = kwargs.get("identity")
        if not identity and kwargs.get("parent"):
            identity = "batch:" + kwargs["parent"] + ":" + kwargs["step"]
        if identity is not None:
            local._text(identity, "shared adapter request identity")
        with gate.locked():
            current = gate.committed(intent["role"])
            if current is None or not storage.same(current, intent):
                raise ValueError("Runtime no longer owns its original shared member.")
            with read_database(gate.store) as db:
                original = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' "
                    "AND scope_id='' AND request_id=?", (identity,)).fetchone() if identity else None
            if method == "open" and intent["role"] == "peer":
                system = storage.confirmed_system(gate.group, intent["member"], require_open=original is None)
                if not storage.same(system, intent["system"]):
                    raise ValueError("Peer open differs from its original confirmed owner.")
            if method == "close":
                expected = "terminate" if intent["role"] == "owner" else "disconnect"
                if params.get("action") != expected:
                    raise ValueError("Shared owner terminates; a peer only disconnects its own connection.")
                if intent["role"] == "owner" and original is None and gate.close_blocked(params.get("connection_id")):
                    raise _WaitForPeer("The committed peer must finish before owner termination.")
            return super().adapter_request(method, params, **kwargs)


class _Services(InteractionProcedureServices):
    def close_system(self, store, journal_id, params):
        self._check(store, journal_id, params, "close_system")
        role = self.coordinator._member_intent["role"]
        action = "terminate" if role == "owner" else "disconnect"
        if params.get("action") != action:
            return error_result("rejected", "shared_close_action", "Shared " + role + " requires " + action + ".")
        try:
            return super().close_system(store, journal_id, params)
        except _WaitForPeer:
            return _pending("The committed peer must finish before owner termination.")


class _Runner(InteractionEvaluationRunner):
    def __init__(self, *args, group_gate, member_intent, **kwargs):
        self._group_gate, self._member_intent = group_gate, member_intent
        super().__init__(*args, **kwargs)

    def _make_coordinator(self, *args, **kwargs):
        return _Coordinator(*args, gate=self._group_gate, intent=self._member_intent, **kwargs)

    def _make_services(self, coordinator):
        return _Services(coordinator, generators=self.generators)

    def _connection_close_action(self, connection):
        action = super()._connection_close_action(connection)
        if action == "terminate" and connection["termination_confirmed_at"] is None:
            # Persist the exact original close intent while join is excluded.
            # The inherited cleanup dispatches and polls outside this short lock.
            try:
                self.coordinator.adapter_request("close", {"connection_id": connection["connection_id"], "action": action},
                    identity="batch:cleanup:" + self.run_id + ":" + connection["connection_id"],
                    connection=connection["connection_id"])
            except _WaitForPeer:
                return None
        return action


def _resolve(group, intent):
    from ._local_shared_providers import resolve_registered_shared_member

    return resolve_registered_shared_member(group, intent)


def _start_member(gate, intent, *, host=None):
    member = intent["member"]
    _startup(gate.group, gate.directory, intent)
    review, (candidate, functions, procedure) = _resolve(gate.group, intent)
    if not review["ready"] or not storage.same(review, member["review"]):
        raise ValueError("Shared providers differ from the original approved review.")
    with gate.locked():
        if not storage.same(gate.committed(intent["role"]), intent):
            raise ValueError("Shared startup lost its original member identity.")
        allocate_evaluation(gate.store, member["evaluation_ref"], member["runtime"], run_id=member["run_id"])
        run = _read_run(gate.group, intent)
        if _terminal(run):
            return None
        if (_cancel_requested(gate.group, gate.directory, intent["role"])
                and run["admitted_at"] is None and _startup(gate.group, gate.directory, intent) is None):
            reject_evaluation(gate.store, member["run_id"], "Cancelled before shared provider startup.")
            return None
        _write_startup(gate.group, gate.directory, intent)
    args = {"state_dir": Path(member["state_dir"]) / "controller-state", "candidate_backend": candidate,
        "procedure_backend": procedure, "function_backend": functions,
        "initialization_schema": review["host_binding"]["resolution"]["initialization_schema"],
        "environment": member["environment"], "run_id": member["run_id"], "group_gate": gate, "member_intent": intent}
    if intent["role"] == "owner":
        args["approved_host_resolution"] = review["host_binding"]["resolution"]
    else:
        if host is None or host.provider_id != intent["system"]["provider_id"]:
            raise ValueError("Peer requires the same process's original owner host.")
        args["shared_host"] = host
    return _Runner(gate.store, member["evaluation_ref"], member["runtime"], **args)


def _cancel_procedure(store, runner):
    execution = read_execution(store, runner.procedure_execution_id)
    state = execution["state"]
    if (state["status"] not in local._TERMINAL or state["uncertainty"]) and execution["backend_execution_id"]:
        runner.procedure_backend.cancel(execution["backend_execution_id"])


def _reject_unstarted(gate, intent):
    """Cancel before the durable effects boundary without needing live providers."""
    with gate.locked():
        startup = _startup(gate.group, gate.directory, intent)
        if not _cancel_requested(gate.group, gate.directory, intent["role"]):
            return False
        run = _read_run(gate.group, intent)
        if _terminal(run):
            return True
        if startup is not None or (run is not None and run["admitted_at"] is not None):
            return False
        member = intent["member"]
        allocate_evaluation(gate.store, member["evaluation_ref"], member["runtime"], run_id=member["run_id"])
        reject_evaluation(gate.store, member["run_id"], "Cancelled before shared provider startup.")
        return True


def resume_shared_group(store, *, state_dir, group_id, cancel_event=None, poll_seconds=0.05):
    """Drive exact registered work; cancel_event only pauses this controller.

    Durable cancellation goes through original procedure cancellation and runner
    closure, including unknown calls, revocation, advances and closing polls.
    """
    if type(poll_seconds) not in (int, float) or not math.isfinite(poll_seconds) or not 0 < poll_seconds <= 5:
        raise ValueError("poll_seconds must be greater than 0 and at most 5.")
    local._posix()
    gate = _Gate(store, state_dir, group_id)
    directory = _driver_path(gate.directory, create=True)
    runners = {}
    with local._controller_lock(directory):
        controller = {"format": _DRIVER_FORMAT, "registration_id": gate.group["registration_id"],
            "last_started_at": local._now(), "last_stopped_at": None, "last_error": None}
        local._write_json(directory, "controller.json", controller)
        try:
            while cancel_event is None or not cancel_event():
                with gate.locked():
                    intents = {role: gate.committed(role) for role in ("owner", "peer")}
                for role in ("peer", "owner"):
                    intent = intents[role]
                    if intent is not None:
                        _reject_unstarted(gate, intent)
                owner = intents["owner"]
                owner_done = _terminal(_read_run(gate.group, owner))
                peer = intents["peer"]
                peer_done = peer is None or _terminal(_read_run(gate.group, peer))
                if owner_done and not peer_done:
                    raise ValueError("An unfinished peer cannot recover through a finished owner.")
                if not owner_done and "owner" not in runners:
                    started = _start_member(gate, owner)
                    if started is not None:
                        runners["owner"] = started
                if peer is not None and not peer_done and "peer" not in runners:
                    if "owner" not in runners:
                        raise ValueError("Peer recovery requires its original owner host.")
                    started = _start_member(gate, peer, host=runners["owner"].host)
                    if started is not None:
                        runners["peer"] = started
                for role in ("peer", "owner"):
                    runner, intent = runners.get(role), intents[role]
                    if runner is None or _terminal(_read_run(gate.group, intent)):
                        continue
                    if _cancel_requested(gate.group, gate.directory, role):
                        _cancel_procedure(gate.store, runner)
                    runner.step()
                _settle_cancels(gate)
                with gate.locked():
                    current = [gate.committed(role) for role in ("owner", "peer")]
                    finished = all(intent is None or _terminal(_read_run(gate.group, intent)) for intent in current)
                if finished:
                    break
                time.sleep(poll_seconds)
        except BaseException as error:
            controller["last_error"] = str(error)[:local._MAX_ERROR]
            raise
        finally:
            try:
                if "peer" in runners:
                    runners["peer"].close()
            finally:
                try:
                    if "owner" in runners:
                        runners["owner"].close()
                finally:
                    controller["last_stopped_at"] = local._now()
                    local._write_json(directory, "controller.json", controller)
    return shared_driver_status(store, state_dir=state_dir, group_id=group_id)
