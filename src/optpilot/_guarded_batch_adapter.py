"""Experimental post-admission Adapter host with one guarded native identity.

The SDK provider and all descendant processes run in one private PID
namespace. Disconnecting the owner only closes transport. Reconnecting never
rebuilds a lost SDK journal or starts another provider after native exit.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import socket
import stat
import subprocess
import threading
import time

from ._batch_adapter_host_rpc import ChannelClosed, Peer
from ._batch_coordinator import committed_batch_receipt
from ._content_identity import request_digest
from ._docker_execution_host_guard import _handoff, _verify_target
from ._docker_execution_supervisor import ensure_supervised
from ._evaluation_calls import _intent
from ._evaluation_execution_deadlines import hard_terminal, prepare_guarded, require_window
from ._evaluation_executions import prepare_execution, read_execution, update_execution
from ._evaluation_lifecycle import _program_inactive, begin_candidate_close, finish_candidate_close
from ._evaluation_measurements import (
    _assignment, _control_journal, admit_measurement, finish_measurement, read_measurement, request_measurement_close,
)
from ._evaluation_records import _connection, _guard
from ._evaluation_requests import _read_request
from ._evaluation_store import fixed_definition, get_actor, read_json
from ._evaluation_wall_time import applied_wall_time_limits
from ._experiment_store import database, encode, read_database
from .adapter_runtime import AdapterRuntime
from .batch_adapter_runtime import BatchAdapterHost
from .definition_resources import read_directory
from .docker_execution_backend import DockerExecutionBackend
from .evaluation_ledger import read_evaluation
from .sdk.protocol import DEFAULT_MAX_LINE_BYTES, _validator, decode_json, encode_json


_FORMAT = "optpilot.batch-adapter-guarded.v1"
_BRIDGE = Path(__file__).with_name("_batch_adapter_guarded_bridge.py")
_TERMINAL = ("succeeded", "failed", "cancelled", "rejected")
_CLEANUP_METHODS = frozenset({"poll", "close", "inspect_call", "cancel_call", "set_access"})
_MEASUREMENT_TERMINAL = ("completed", "failed", "cancelled", "unsupported")


def _check_backend(backend):
    if (type(backend) is not DockerExecutionBackend or not backend.config.get("native_engine_reads")
            or not backend.config.get("hard_wall_time") or backend.config.get("meter_execution_count")):
        raise ValueError("The guarded Adapter requires a dedicated native Docker deployment.")


def _deadline(store, run_id):
    clocks = applied_wall_time_limits(store, run_id)
    if (len(clocks) != 1 or clocks[0]["meter"] != "wall_time_seconds" or clocks[0]["enforcement"] != "hard"
            or set(clocks[0]) != {"meter", "enforcement", "deadline"}):
        raise ValueError("The guarded Adapter requires the original global hard deadline.")
    return clocks[0]["deadline"]


def _input(store, run_id, resolution):
    environment_version = resolution["environment_version"]
    with database(store) as db:
        environment = fixed_definition(db, environment_version, "Environment")["spec"]
        interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
    if environment["mode"] != "create" or len(interface["operations"]) != 1 or interface["events"]:
        raise ValueError("This Adapter requires one create-mode operation without events.")
    operation, contract = next(iter(interface["operations"].items()))
    program = environment["implementation"]
    if (contract["call_mode"] not in ("proactive", "both") or resolution.get("format") != _FORMAT
            or encode(resolution["program"]) != encode(program)
            or resolution["configuration"] != {"run_id": run_id, "environment_version": environment_version}):
        raise ValueError("Guarded Adapter differs from the fixed Environment or Evaluation.")
    options = {"state_dir": "/work/provider", "deployment": resolution, "coordinator_id": "coordinator:" + run_id,
               "operation": operation, "arguments_schema": contract["arguments_schema"],
               "result_schema": contract["result_schema"], "initialization_schema": resolution["initialization_schema"],
               "config": environment["config"]}
    return {"command": program["command"], "source": program["source"], "resources": [resolution["dependencies"]],
            "stdin": options}


def _verified(store, run_id, execution_id, backend):
    _check_backend(backend)
    run = read_evaluation(store, run_id)
    resolution = run["resolution"]["batch"]["host"]
    execution = read_execution(store, execution_id)
    request = execution["request"]
    if (run["admitted_at"] is None or execution["submission_id"] != "adapter:" + run_id
            or execution["backend_id"] != backend.backend_id or execution["cause_journal_id"] is not None
            or execution["links"] != [{"kind": "evaluation_run", "id": run_id}]
            or resolution.get("format") != _FORMAT
            or encode(execution["backend_binding"]) != encode(resolution["backend_binding"])
            or encode(execution["backend_binding"]["config"]) != encode(backend.config)
            or encode(execution["backend_description"]) != encode(resolution["backend_description"])
            or encode(execution["backend_description"]) != encode(backend.describe())
            or encode(execution["input"]) != encode(_input(store, run_id, resolution))
            or request.get("backend_id") != backend.backend_id or request.get("implementation") != backend.implementation
            or request.get("image_id") != backend.config["image_id"] or request.get("host_guard") != "pid1-usr1.v1"
            or "procedure_channel" in request or "deadline" in request or "stdin_profile" in request
            or encode(request["input"]) != encode(execution["input"])
            or encode(request.get("hard_deadline")) != encode(_deadline(store, run_id))):
        raise ValueError("The guarded Adapter must retain its original native execution, scope and deadline.")
    return execution


def _final(execution):
    return bool(execution["state"]["status"] in _TERMINAL and hard_terminal(execution)
                and execution["result"] and execution["result"]["status"] != "pending")


def _same_incarnation(execution, job, state):
    """A restart with an unchanged Docker ID is still a different provider."""
    if state["status"] == "rejected":
        return state.get("backend_execution_id") == job["container_id"]
    original, observed = job.get("native"), state["native"]
    if not original or state.get("backend_execution_id") != job["container_id"]:
        return False
    if (observed["created_at"] != original["Created"]
            or observed["state"]["StartedAt"] != original["State"]["StartedAt"]):
        return False
    offer = job.get("host_release_intent")
    if offer is None:
        # A failed pre-release startup can be terminal. It never proves the
        # admitted service ran successfully.
        return state["status"] in ("failed", "cancelled")
    return offer == {"submission": execution["submission_id"], "backend_id": execution["backend_id"],
                     "container_id": job["container_id"], "request_digest": execution["request_digest"],
                     "deadline": execution["request"]["hard_deadline"], "started_at": observed["state"]["StartedAt"]}


def reconcile_guarded_adapter(store, run_id, execution_id, backend):
    """Observe the original Adapter only, even after the controller is gone.

    No dispatch, signalling, service connection or execution preparation.
    A lost observation is never sufficient for lifecycle closure.
    """
    execution = _verified(store, run_id, execution_id, backend)
    if _final(execution):
        return True
    submission = execution["submission_id"]
    job = backend.journal.read(submission)
    if job is None:
        return False
    if (encode(job["request"]) != encode(execution["request"]) or
            execution["backend_execution_id"] not in (None, job["container_id"])):
        raise ValueError("Original Adapter container identity changed.")
    state = backend.inspect(submission, execution["backend_execution_id"])
    if state["uncertainty"] or state["status"] not in _TERMINAL:
        return False
    candidate = {**execution, "state": state, "backend_execution_id": state.get("backend_execution_id")}
    if not hard_terminal(candidate) or not _same_incarnation(execution, job, state):
        return False
    result = backend.submission_result(submission)
    return _final(update_execution(store, execution_id, state=state, result=result))


class GuardedAdapterDeployment:
    """Internal experiment only. No production admission or platform claim."""

    def __init__(self, backend, dependencies):
        _check_backend(backend)
        self.backend, self.dependencies = backend, dependencies
        self.bridge = _BRIDGE.read_bytes()

    def resolve(self, store, environment_version, deployment, initialization_schema):
        read_directory(store, self.dependencies)
        with database(store) as db:
            program = fixed_definition(db, environment_version, "Environment")["spec"]["implementation"]
        source = read_directory(store, program["source"])
        command = program["command"]
        script = len(command) == 2 and command[1].endswith(".py") and any(
            f["kind"] == "file" and f["path"] == command[1] for f in source["entries"])
        if (command[0] not in ("python", "python3") or
                (command[1:] != ["-m", "optpilot._batch_adapter_guarded"] and not script)):
            raise ValueError("An explicit guarded Adapter module or declared script is required.")
        resolution = {"format": _FORMAT, "environment_version": environment_version, "configuration": deployment,
                      "initialization_schema": _validator(initialization_schema).schema, "program": program,
                      "dependencies": self.dependencies, "bridge_sha256": hashlib.sha256(self.bridge).hexdigest(),
                      "backend_binding": self.backend.binding(store), "backend_description": self.backend.describe()}
        _input(store, deployment["run_id"], resolution)
        return resolution

    def activate(self, store, run_id, *, state_dir, broker_factory):
        return GuardedBatchAdapterHost(self, store, run_id, state_dir=state_dir, broker_factory=broker_factory)


class GuardedBatchAdapterHost:
    _handle = BatchAdapterHost._handle
    attach = BatchAdapterHost.attach
    acknowledge = BatchAdapterHost.acknowledge
    session_metadata = BatchAdapterHost.session_metadata

    def __init__(self, deployment, store, run_id, *, state_dir, broker_factory):
        import fcntl

        self.backend, self.store, self.run_id = deployment.backend, store, run_id
        self.deployment = read_evaluation(store, run_id)["resolution"]["batch"]["host"]
        self.environment_version = self.deployment["environment_version"]
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (self.state_dir.is_symlink() or self.deployment.get("format") != _FORMAT
                or self.deployment["bridge_sha256"] != hashlib.sha256(deployment.bridge).hexdigest()
                or self.deployment["dependencies"] != deployment.dependencies
                or self.deployment["backend_description"] != self.backend.describe()
                or self.deployment["backend_binding"] != self.backend.binding(store)):
            raise ValueError("Adapter activation requires the original fixed deployment.")
        self._bridge = deployment.bridge.decode()
        self._lock_fd = os.open(self.state_dir / ".host.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self._init_transport(broker_factory)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._activate()
            self._attach_clients()
        except BaseException:
            self.close()
            raise

    def _init_transport(self, broker_factory):
        self._closed = self._finishing = False
        self._peer = self._runtime = self._ready_value = self._broker = None
        self._clients = []
        self._ready = threading.Event()
        self._broker_factory = broker_factory
        self.submission = "adapter:" + self.run_id

    def _activate(self):
        backend = self.backend
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                             (backend.backend_id, self.submission)).fetchone()
        if row:
            self.execution_id = row[0]
        else:
            deadline = _deadline(self.store, self.run_id)
            require_window(deadline)
            payload = _input(self.store, self.run_id, self.deployment)
            baseline = backend.prepare(payload, [])
            if not baseline["ready"]:
                raise ValueError("Guarded Adapter native deployment is not ready.")
            prepared = prepare_guarded(backend, backend.prepare, payload, baseline, deadline)
            execution = prepare_execution(self.store, submission_id=self.submission,
                backend_binding=self.deployment["backend_binding"], backend_description=self.deployment["backend_description"],
                input=payload, prepared=prepared, links=[{"kind": "evaluation_run", "id": self.run_id}])
            self.execution_id = execution["execution_id"]
        execution = _verified(self.store, self.run_id, self.execution_id, backend)
        self.request = execution["request"]
        self.deadline = self.request["hard_deadline"]
        if execution["state"]["status"] in _TERMINAL:
            raise ValueError("A terminal Adapter cannot be relaunched.")
        job = backend.journal.read(self.submission)
        if execution["backend_execution_id"] is not None and (
                job is None or job["container_id"] != execution["backend_execution_id"]):
            raise ValueError("Adapter native identity is missing or changed.")
        if job is not None and encode(job["request"]) != encode(self.request):
            raise ValueError("Adapter native request differs.")
        require_window(self.deadline)
        state = backend.submit(self.submission, self.request)
        if state["uncertainty"]:
            raise RuntimeError("Guarded Adapter submission is uncertain.")
        if state["status"] in _TERMINAL:
            reconcile_guarded_adapter(self.store, self.run_id, self.execution_id, backend)
            raise RuntimeError("Original Adapter is already terminal.")
        execution = update_execution(self.store, self.execution_id, state=state)
        if state["status"] != "running":
            raise RuntimeError("Original Adapter startup remains unconfirmed.")
        self.identity = execution["backend_execution_id"]
        ensure_supervised(backend, execution)
        self._startup_until = time.monotonic() + 20
        while self._remaining() > 0:
            if "host_release_intent" in backend.journal.read(self.submission):
                return
            time.sleep(.03)
        raise TimeoutError("No original Adapter release authorization.")

    def _remaining(self):
        return max(0, min(self._startup_until - time.monotonic(), self.deadline - 2 - time.time()))

    def _client(self, which, token, child=None):
        require_window(self.deadline)
        job = self._connection_job()
        native = self.backend._inspect(self.identity, self.request)
        if (job["host_release_intent"]["container_id"] != self.identity or
                job["host_release_intent"]["deadline"] != self.deadline or
                job["host_release_intent"]["started_at"] != native["State"]["StartedAt"] or
                not _verify_target(native, job) or native["State"]["Paused"]):
            raise ValueError("Original Adapter is no longer available.")
        command, environment = self.backend._cli_command(["container", "exec", "--interactive", "--user", "0:0",
            self.identity, "/usr/local/bin/python3", "-I", "-S", "-B", "-c", self._bridge, which, token])
        process = subprocess.Popen(command, env=environment, close_fds=True, bufsize=0,
            stdin=subprocess.PIPE if child is None else child, stdout=subprocess.PIPE if child is None else child,
            stderr=subprocess.PIPE if child is None else subprocess.DEVNULL)
        self._clients.append(process)
        return process

    def _connection_job(self):
        return self.backend.journal.read(self.submission)

    def _connect_clients(self):
        token = os.urandom(16).hex()
        self._public = self._client("public", token)
        parent, child = socket.socketpair()
        try:
            self._peer = Peer(parent, self._handle)
            self._client("private", token, child)
        finally:
            child.close()
        while not self._ready.wait(.05):
            if self._remaining() <= 0 or self._peer.closed.is_set() or any(p.poll() is not None for p in self._clients):
                raise RuntimeError("Guarded Adapter handshake failed.")

    def _attach_clients(self):
        self._connect_clients()
        self.process = self._public
        manifest = self.state_dir / "guarded-provider.json"
        value = self._manifest(self._ready_value)
        if manifest.is_symlink():
            raise ValueError("Adapter provider record is a symlink.")
        if manifest.exists():
            if manifest.read_bytes() != value:
                raise ValueError("The original Adapter provider changed.")
        else:
            with manifest.open("xb") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())

    def _manifest(self, announcement):
        info = os.fstat(self._lock_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                not os.path.samestat(info, (self.state_dir / ".host.lock").lstat())):
            raise ValueError("The guarded Adapter ownership lock is missing or changed.")
        return encode_json({"execution_id": self.execution_id, "container": self.identity, "ready": announcement,
                            "lock": [info.st_dev, info.st_ino]})

    def finish_guarded(self):
        if not self._finishing:
            self._finishing = True
            if not self._closed:
                try:
                    self._peer.call("finish", {"provider_id": self.provider_id}, timeout=1)
                except (TimeoutError, ChannelClosed, OSError):
                    pass
                # A private acknowledgement requests drain. It is never the
                # evidence for completion. Require the native observation below.
                self._disconnect()
        return reconcile_guarded_adapter(self.store, self.run_id, self.execution_id, self.backend)

    def _disconnect(self):
        if self._runtime is not None:
            self._runtime.close()
            self._runtime = None
        if self._peer is not None:
            self._peer.close()
            self._peer.join()
            self._peer = None
        for client in self._clients:
            for stream in (client.stdin, client.stdout, client.stderr):
                if stream is not None:
                    stream.close()
            try:
                client.wait(timeout=1)
            except subprocess.TimeoutExpired:
                # Only reap the Popen object for this controller's own CLI
                # transport. The separately supervised Adapter keeps running.
                client.kill()
                client.wait(timeout=2)
        self._clients.clear()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._disconnect()
            finally:
                os.close(self._lock_fd)


def _staged_revocation(db, journal_id, assignment_id):
    """Bind a cleanup write to the exact pending revision of a closing measurement."""
    assignment = _assignment(db, assignment_id)
    journal, measurement = _control_journal(db, assignment, journal_id)
    actor = get_actor(db, assignment["actor_run_id"])
    if (measurement["status"] != "closing" or not assignment["active"]
            or assignment["pending_journal_id"] != journal_id
            or journal["params"]["active"] is not False
            or journal["params"]["expected_revision"] != assignment["revision"]
            or journal["request_id"] != f"batch:control:{assignment_id}:{assignment['revision'] + 1}"
            or any(journal[key] is not None for key in ("actor_run_id", "parent_journal_id", "step_key"))
            or not actor["managed"] or actor["role"] != "candidate"
            or actor["candidate_run_id"] != measurement["candidate_run_id"]
            or actor["evaluation_run_id"] != measurement["evaluation_run_id"]
            or assignment["source_key"] != "candidate:" + actor["binding"]):
        raise ValueError("Recovery requires the original staged control revocation.")
    return journal


def _check_control_receipt(request, binding):
    # An already terminal response bypasses AdapterRuntime.submit on retry.
    marker = request["progress"].get("adapter_transport", {})
    if (encode(marker.get("binding")) != encode(binding)
            or marker.get("received", {}).get("result_digest") != request_digest(request["terminal"])):
        raise ValueError("Missing original Adapter control receipt.")


class _CleanupTransport(AdapterRuntime):
    """The saved request is checked inside the same transaction as its wire pin."""

    def __init__(self, *args, owner, **kwargs):
        self._owner = owner
        super().__init__(*args, **kwargs)

    def _check_request(self, request):
        owner = self._owner
        require_window(owner.deadline)
        method, connection, params = request["method"], request["connection_id"], request["params"]
        if (owner._closed or owner._finishing or request["evaluation_run_id"] != owner.run_id
                or request["environment_version"] != owner.environment_version
                or method not in _CLEANUP_METHODS or connection not in owner._connections
                or not isinstance(params, dict) or params.get("connection_id") != connection
                or (method == "close" and params.get("action") != "terminate")
                or (method in ("inspect_call", "cancel_call") and (connection, params.get("call_id")) not in owner._calls)):
            raise ValueError("Recovery permits only cleanup of the original confirmed Adapter connections.")
        if method == "set_access":
            assignment = params.get("assignment_id")
            if (params.get("active") is not False or (connection, assignment) not in owner._assignments
                    or not request.get("journal_id")):
                raise ValueError("Adapter recovery cannot grant access or change another assignment.")
            # _pin holds the journal write transaction. The separate reader sees
            # the committed stage and cannot observe a replacement during pinning.
            with read_database(self.store) as db:
                original = _staged_revocation(db, request["journal_id"], assignment)
                if encode(original) != encode(request):
                    raise ValueError("The staged control revocation changed.")
        return super()._check_request(request)


class _RecoveryHost:
    # Reuse only transport and drain operations. There is deliberately no
    # activation path or writable provider bootstrap on this host.
    _init_transport = GuardedBatchAdapterHost._init_transport
    _remaining = GuardedBatchAdapterHost._remaining
    _client = GuardedBatchAdapterHost._client
    _connect_clients = GuardedBatchAdapterHost._connect_clients
    _manifest = GuardedBatchAdapterHost._manifest
    _disconnect = GuardedBatchAdapterHost._disconnect
    close = GuardedBatchAdapterHost.close
    finish_guarded = GuardedBatchAdapterHost.finish_guarded

    def __init__(self, store, run_id, execution_id, backend, broker_factory):
        import fcntl

        self.store, self.run_id, self.execution_id, self.backend = store, run_id, execution_id, backend
        run = read_evaluation(store, run_id)
        batch = run["resolution"]["batch"]
        self.state_dir = Path(batch["state_dir"]) / "adapter"
        self.coordinator_id = "coordinator:" + run_id
        if (not self.state_dir.is_absolute() or self.state_dir.is_symlink() or self.state_dir.parent.is_symlink()
                or batch["coordinator_id"] != self.coordinator_id):
            raise ValueError("Recovery requires the original Adapter controller directory and coordinator.")
        self._init_transport(broker_factory if broker_factory is not None else lambda *_: None)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        self._lock_fd = os.open(self.state_dir / ".host.lock", flags)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._load_original(batch, flags)
            self._connect_clients()
            if self._manifest(self._ready_value) != self._original:
                raise ValueError("The original Adapter handshake changed.")
        except BaseException:
            self.close()
            raise

    def _load_original(self, batch, flags):
        execution = _verified(self.store, self.run_id, self.execution_id, self.backend)
        run = read_evaluation(self.store, self.run_id)
        state = execution["state"]
        self.identity = execution["backend_execution_id"]
        if (run["activity_ended_at"] is not None or run["sealed_at"] is not None
                or batch != run["resolution"]["batch"] or self.backend.resource_store.resolve() != Path(self.store).resolve()
                or state["status"] != "running" or state["uncertainty"] or not self.identity):
            raise ValueError("Recovery requires the running original Adapter and Evaluation.")
        self.deployment = batch["host"]
        self.environment_version = self.deployment["environment_version"]
        self.request = execution["request"]
        self.deadline = self.request["hard_deadline"]
        require_window(self.deadline)
        bridge = _BRIDGE.read_bytes()
        if hashlib.sha256(bridge).hexdigest() != self.deployment["bridge_sha256"]:
            raise ValueError("The original Adapter bridge is unavailable.")
        self._bridge = bridge.decode()
        with os.fdopen(os.open(self.state_dir / "guarded-provider.json", flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Missing original Adapter provider record.")
            self._original = stream.read(DEFAULT_MAX_LINE_BYTES + 1)
        record = decode_json(self._original)
        if (not isinstance(record, dict) or not isinstance(record.get("ready"), dict)
                or self._manifest(record["ready"]) != self._original):
            raise ValueError("Adapter provider record or original ownership lock changed.")
        binding = encode({"provider_id": record["ready"]["provider_id"], "deployment": self.deployment})
        with database(self.store) as db:
            db.execute("BEGIN")
            self._connections = {}
            for row in db.execute("""SELECT connection_id,system_id,resolution_json FROM evaluation_connections
                    WHERE evaluation_run_id=? AND environment_version=?""", (self.run_id, self.environment_version)):
                if row["resolution_json"] != binding:
                    raise ValueError("A saved connection belongs to another Adapter provider.")
                self._connections[row["connection_id"]] = row["system_id"]
            self._calls = {(row[0], row[1]) for row in db.execute("""SELECT m.connection_id,c.call_id
                FROM evaluation_calls c JOIN evaluation_measurements m USING(measurement_id)
                WHERE m.evaluation_run_id=?""", (self.run_id,)) if row[0] in self._connections}
            self._assignments = {(row[0], row[1]) for row in db.execute("""SELECT m.connection_id,a.assignment_id
                FROM evaluation_control_assignments a JOIN evaluation_measurements m USING(measurement_id)
                WHERE m.evaluation_run_id=?""", (self.run_id,)) if row[0] in self._connections}
        self._execution = execution
        self._startup_until = time.monotonic() + 8

    def _connection_job(self):
        # Check the exact original release before *each* bridge. _client also
        # checks live native state and incarnation immediately before exec.
        execution = self._execution
        job = _handoff(self.backend, {"submission": self.submission, "backend_id": execution["backend_id"],
            "container_id": self.identity, "request_digest": execution["request_digest"], "deadline": self.deadline})
        if (job["cancel_requested"] or self.backend.journal.endpoint_identity() is None
                or not _same_incarnation(execution, job, execution["state"])
                or job["native"]["State"]["Pid"] != execution["state"]["native"]["state"]["Pid"]
                or self._manifest(decode_json(self._original)["ready"]) != self._original):
            raise ValueError("No matching original running Adapter release.")
        return job

    def _handle(self, method, params):
        require_window(self.deadline)
        if self._closed or self._finishing:
            raise ValueError("Adapter recovery has closed.")
        if method == "ready":
            if self._manifest(params) != self._original:
                raise ValueError("The original Adapter provider or method contracts changed.")
        elif method in ("broker.inspect", "broker.cancel") and self._broker is not None:
            intent = params["intent"] if method == "broker.cancel" else params
            connection, call_id = intent["connection_id"], intent["call_id"]
            if (connection, call_id) not in self._calls:
                raise ValueError("Recovery requires an original Adapter call.")
            with database(self.store) as db:
                db.execute("BEGIN")
                journal = _intent(db, call_id)
                binding = {"provider_id": self.provider_id, "deployment": self.deployment}
                if (not journal or journal["connection_id"] != connection or
                        journal["progress"].get("adapter_transport", {}).get("binding") != binding):
                    raise ValueError("Missing original Adapter call binding.")
                initial = db.execute("SELECT initial_blob FROM evaluation_connections WHERE connection_id=?",
                                     (connection,)).fetchone()[0]
                expected = {**journal["params"], "call_id": call_id, "provider_id": self.provider_id,
                    "system_id": self._connections[connection], "submission_id": "batch:" + self.provider_id + ":" + call_id,
                    "config": self.request["input"]["stdin"]["config"], "initial": read_json(db, initial)}
                if encode(intent) != encode(expected):
                    raise ValueError("Recovery broker intent differs from the original Adapter call.")
        else:
            raise ValueError("No private bootstrap or new work is permitted during recovery.")
        return BatchAdapterHost._handle(self, method, params)

    def attach(self, **kwargs):
        if self._runtime is not None or self._closed or self._finishing:
            raise ValueError("Recovery transport is already attached or has closed.")
        self._runtime = _CleanupTransport.from_process(self.store, self._public, owner=self,
            environment_version=self.environment_version, provider_id=self.provider_id, deployment=self.deployment,
            methods={name: self.methods[name] for name in _CLEANUP_METHODS}, **kwargs)
        return self._runtime

    def session_metadata(self, connection_id, *, timeout=30):
        require_window(self.deadline)
        if connection_id not in self._connections:
            raise ValueError("Unknown original Adapter connection.")
        return BatchAdapterHost.session_metadata(self, connection_id, timeout=timeout)

    def acknowledge(self, receipt, *, timeout=30):
        require_window(self.deadline)
        if (receipt["connection_id"] not in self._connections or
                encode(receipt) != encode(committed_batch_receipt(self.store, receipt["receipt_id"],
                    provider_id=self.provider_id, deployment=self.deployment, coordinator_id=self.coordinator_id))):
            raise ValueError("Recovery may only acknowledge original committed poll receipts.")
        return BatchAdapterHost.acknowledge(self, receipt, timeout=timeout)


@contextmanager
def reconnect_guarded_adapter(store, run_id, execution_id, backend, *, broker_factory=None):
    """Attach solely to the original released provider for verified cleanup.

    Busy ownership raises BlockingIOError without waiting. No lock, provider
    manifest or execution is created. A caller may explicitly supply an
    inspect/cancel-only broker for original calls. Leaving the context only
    drops these clients and ownership. Drain requires explicit finish_guarded.
    """
    host = _RecoveryHost(store, run_id, execution_id, backend, broker_factory)
    try:
        yield host
    finally:
        host.close()


def _original_measure(coordinator, measurement):
    """Verify the existing permission and dispatch receipts without invoking a handler."""
    from ._batch_services import BatchProcedureServices
    from ._evaluation_computations import _get_computation, _view as computation_view
    from .procedure_services import FORMAT, ProcedureServiceGateway

    if (measurement["evaluation_run_id"] != coordinator.run_id
            or measurement["environment_version"] != coordinator.environment_version):
        raise ValueError("Recovery cannot adopt a foreign measurement.")
    original = measurement["submission"]
    procedure = original["actor_run_id"]
    gateway = ProcedureServiceGateway(coordinator.store, coordinator.run_id, {}, None)
    with read_database(coordinator.store) as db:
        run, actor, _, resolution = gateway._scope(db, procedure)
        if not _program_inactive(db, actor):
            return None
        _guard(db, coordinator.coordinator_id, measurement["system_id"])
        connection = _connection(db, measurement["connection_id"])
        service = resolution["services"].get("measure", {})
        if (connection["resolution_json"] != encode(coordinator.transport.binding)
                or service.get("callable") != BatchProcedureServices.measure.__qualname__
                or service.get("binding") != {"environment_version": coordinator.environment_version}):
            raise ValueError("The original batch service or provider changed.")
        instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
        if any(instance["background"].values()):
            raise ValueError("Independent recovery does not run background work.")
        for item in measurement["assignments"]:
            binding = get_actor(db, item["actor_run_id"])
            if (not binding["managed"] or binding["role"] != "candidate"
                    or binding["evaluation_run_id"] != coordinator.run_id
                    or binding["candidate_run_id"] != measurement["candidate_run_id"]
                    or item["source_key"] != "candidate:" + binding["binding"]):
                raise ValueError("Independent recovery requires the original managed ValueBindings.")
            if item["revision"]:
                key = f"batch:control:{item['assignment_id']}:{item['revision']}"
                row = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND request_id=?",
                                 (key,)).fetchone()
                if row is None:
                    raise ValueError("Missing original control revision.")
                control, _ = _control_journal(db, _assignment(db, item["assignment_id"]), row[0])
                expected = {"assignment_id": item["assignment_id"], "revision": item["revision"],
                            "active": item["active"], "boundary": item["confirmed_boundary"]}
                if (encode(control["terminal"]) != encode({"outcome": "ok", "value": expected})
                        or control["progress"].get("control_change", {}).get("confirmed") is not True):
                    raise ValueError("The original Adapter control revision changed.")
                _check_control_receipt(control, coordinator.transport.binding)
        # Measurement submission IDs are distinct from service IDs. Multiple
        # service IDs for one submission cannot establish which reply was lost.
        matches = []
        for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE
                evaluation_run_id=? AND channel='service' AND method='measure'""", (coordinator.run_id,)):
            saved = _read_request(db, row[0])
            request = saved["params"].get("request")
            if isinstance(request, dict) and request.get("submission_id") == measurement["submission_id"]:
                matches.append(saved)
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("Ambiguous original measure service identity.")
        journal, = matches
        receipt = journal["progress"].get("procedure_service")
        if not receipt or receipt.get("handler_dispatched") is not True:
            return None
        if (journal["actor_run_id"] != procedure or journal["scope_id"] != procedure
                or original["evaluation_run_id"] != coordinator.run_id
                or encode(journal["params"]) != encode({"request": original["request"]})
                or receipt["format"] != FORMAT or receipt["contract_digest"] != request_digest(resolution)
                or type(receipt.get("dispatched_at")) not in (float, int)
                or (journal["terminal"] is not None and journal["terminal"] != {
                    "outcome": "ok", "value": measurement["measurement_id"]})):
            raise ValueError("The original measure request or handler receipt changed.")
        permission = resolution["permissions"]
        proof = computation_view(db, _get_computation(db, receipt["permissions_computation_id"]))
        access = {"principal": {"role": "procedure", "run_id": procedure}, "service": "measure",
                  "arguments": journal["params"]}
        if (proof["evaluation_run_id"] != run["id"] or proof["purpose"] != "permissions"
                or proof["owner_version"] != run["evaluation_version"]
                or proof["function_pointer"] != "/spec/permissions"
                or proof["cause_journal_id"] != journal["journal_id"]
                or proof["cause_key"] != "service:" + journal["journal_id"] + ":permissions"
                or encode(proof["input"]) != encode(access)
                or proof["resolution"].get("input_digest") != request_digest(access)
                or proof["resolution"].get("grants") != []
                or any(encode(proof["resolution"].get(key)) != encode(permission[key])
                       for key in ("function", "backend_binding", "backend_description"))):
            raise ValueError("The measure permission belongs to a different request or deployment.")
        if proof["finished_at"] is None:
            return None
        if (proof["error"] is not None or proof.get("output") is not True
                or not journal["accepted_at"] <= proof["finished_at"] <= receipt["dispatched_at"]
                    <= measurement["created_at"] <= actor["activity_ended_at"]):
            raise ValueError("The original measure authorization is not confirmed.")
        return journal


def finish_guarded_measurement(coordinator, measurement_id, *, reason):
    """Revoke original access and close the interval without advancing business work.

    The caller owns the settlement and provider locks. Accepted business calls
    and their physical executions still need their independent reconciliation.
    """
    if reason not in ("failed", "cancelled"):
        raise ValueError("Controller loss cannot establish normal measurement completion.")
    store, owner = coordinator.store, coordinator.coordinator_id
    measurement = read_measurement(store, measurement_id)
    if _original_measure(coordinator, measurement) is None:
        return False
    measurement = request_measurement_close(store, measurement_id, reason, coordinator_id=owner)
    candidate = measurement["candidate_run_id"]
    begin_candidate_close(store, candidate)
    if measurement["status"] == "closing":
        for item in measurement["assignments"]:
            pending = item["pending_journal_id"]
            if pending:
                with read_database(store) as db:
                    if _read_request(db, pending)["params"].get("active") is not False:
                        return False  # Never resend a pending grant, even under its original ID.
                    saved = _staged_revocation(db, pending, item["assignment_id"])
                    if saved["terminal"] is not None:
                        _check_control_receipt(saved, coordinator.transport.binding)
            if not coordinator._control(measurement, item, False):
                return False
        boundary = measurement["end"] or coordinator.poll(measurement["connection_id"])
        if boundary is None:
            return False
        finish_measurement(store, measurement_id, coordinator_id=owner,
                           boundary=boundary if measurement["start"] is not None else None)
    finish_candidate_close(store, candidate)
    return True


def confirm_guarded_measurement(coordinator, measurement_id):
    """Complete only the original authorized measure reply for an ended interval."""
    measurement = read_measurement(coordinator.store, measurement_id)
    if (measurement["status"] not in _MEASUREMENT_TERMINAL
            or (measurement["start"] is not None and measurement["end"] is None)
            or any(item["active"] or item["pending_journal_id"] for item in measurement["assignments"])):
        return False
    journal = _original_measure(coordinator, measurement)
    if journal is None:
        return False
    if journal["terminal"] is None:
        # Existing, verified submission only. Its inactive procedure cannot
        # admit new work. This reuses the ledger's protected original reply.
        admit_measurement(coordinator.store, service_journal_id=journal["journal_id"],
                          coordinator_id=coordinator.coordinator_id, reply_when_admitted=True)
    return True
