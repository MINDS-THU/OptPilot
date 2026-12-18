"""Launch an exact fixed batch Adapter ProgramRef with a private local broker.

This is a trusted POSIX host, not a sandbox or an Execution Backend. It records
launch identity, owns the provider subprocess, and gives AdapterRuntime its
actual public stdio. Only the inherited private socket carries broker/bootstrap
operations. No Core store handle, resolved credential, or Backend socket is sent
to the provider; the broker and all native executions remain in the parent.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

from ._adapter_transport_contracts import AdapterMethod
from ._batch_adapter_host_rpc import Peer
from ._evaluation_store import fixed_definition, text
from ._experiment_store import database
from .adapter_runtime import AdapterRuntime
from .definition_resources import freeze_directory, materialize_resource, read_directory
from .sdk.protocol import _validator, decode_json, encode_json


def _copy(value):
    return decode_json(encode_json(value))


def _python_identity(executable):
    path = Path(executable).expanduser().absolute()
    # The initial trusted host deliberately uses its own installed Python and
    # dependencies, with their versions fixed before any provider process runs.
    if path != Path(sys.executable).absolute():
        raise ValueError("The batch host currently requires the configured Core Python executable.")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "version": sys.version, "prefix": sys.prefix,
            "dependencies": dict(sorted((item.metadata["Name"], item.version)
                                        for item in importlib.metadata.distributions() if item.metadata["Name"]))}


def freeze_batch_adapter_program(store):
    """Freeze the real runnable builtin host package as an authoring ProgramRef.

    Authors adding a business worker can materialize this source into an isolated
    writable tree, add that worker, freeze the resulting tree, and declare its
    actual entrypoint. The host always executes the declared command/source.
    """
    with tempfile.TemporaryDirectory(prefix="optpilot-batch-source-") as directory:
        root, source = Path(directory), Path(__file__).parent
        for path in source.rglob("*"):
            if path.is_file() and path.suffix in (".py", ".json", ".sql") and "__pycache__" not in path.parts:
                target = root / "optpilot" / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
                target.chmod(0o644)
        resource = freeze_directory(store, root)
    return {"source": resource, "command": [sys.executable, "-m", "optpilot._batch_adapter_host"],
            "options_schema": {"type": "null"}}


def resolve_batch_host(store, environment_version, *, deployment, initialization_schema=None, python_executable=sys.executable):
    """Freeze the actual host sources and Python identity before process launch.

    Save/reuse the returned value as BatchAdapterHost.resolution. Changing any
    fixed field cannot silently adopt an existing provider or method journal.
    deployment is trusted configuration provenance, never resolved credentials.
    """
    if not isinstance(deployment, dict):
        raise ValueError("deployment must be a fixed JSON object.")
    with database(store) as db:
        program = fixed_definition(db, environment_version, "Environment")["spec"]["implementation"]
    runtime = freeze_batch_adapter_program(store)["source"]
    initial = _validator({"type": "null"} if initialization_schema is None else initialization_schema).schema
    return {"format": "optpilot.batch-adapter-host.v1", "environment_version": environment_version,
            "configuration": _copy(deployment), "program": program, "runtime_source": runtime,
            "interpreter": _python_identity(python_executable), "initialization_schema": initial}


class BatchAdapterHost:
    """An actual declared ProgramRef subprocess plus authenticated private RPC.

    broker_factory(provider_id, deployment) constructs the trusted parent-side
    broker after the fixed provider identity is known. It must durably deduplicate
    submit/cancel and never launch work from inspect. A host restart relaunches
    only this provider process; original native effects retain their identity.
    close() closes transport and waits/reaps this process, without cancelling any
    business execution. Use the public close Adapter method for logical control.
    """

    def __init__(self, store, environment_version, *, state_dir, deployment, coordinator_id,
                 broker_factory, resolution=None, initialization_schema=None, python_executable=sys.executable, startup_timeout=30):
        if os.name != "posix":
            raise NotImplementedError("The batch Adapter host requires inherited POSIX sockets and locks.")
        import fcntl

        if not callable(broker_factory) or not isinstance(deployment, dict):
            raise ValueError("A trusted broker factory and fixed deployment object are required.")
        if isinstance(startup_timeout, bool) or not isinstance(startup_timeout, (int, float)) or not 0 < startup_timeout <= 60:
            raise ValueError("startup_timeout must be positive and at most 60 seconds.")
        self.store, self.environment_version = store, text(environment_version, "environment_version")
        self.state_dir = Path(state_dir).expanduser().absolute()
        self.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.state_dir.is_symlink():
            raise ValueError("Host state must be an ordinary private directory.")
        self.process = self._peer = self._temporary = self._runtime = None
        self._lock_fd = None
        self._closed = False
        self._ready = threading.Event()
        self._ready_value = None
        self._broker = None
        try:
            self._lock_fd = os.open(self.state_dir / ".host.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("An original batch Adapter host still owns this provider directory.") from error
            manifest = self.state_dir / "launch.json"
            if manifest.is_symlink():
                raise ValueError("Host launch identity cannot be a symlink.")
            saved = decode_json(manifest.read_bytes()) if manifest.exists() else None
            if saved is None and (self.state_dir / "provider" / "batch.sqlite3").exists():
                raise ValueError("Host launch identity is missing; existing provider history cannot be adopted.")
            selected = resolution if resolution is not None else (saved["resolution"] if saved else
                resolve_batch_host(store, environment_version, deployment=deployment,
                                   initialization_schema=initialization_schema, python_executable=python_executable))
            self.resolution = _copy(selected)
            self._validate_resolution(deployment, python_executable)
            if initialization_schema is not None and encode_json(initialization_schema) != encode_json(self.resolution["initialization_schema"]):
                raise ValueError("Initialization schema differs from the fixed host resolution.")
            self.deployment = _copy(self.resolution)
            fixed = {"resolution": self.resolution, "coordinator_id": text(coordinator_id, "coordinator_id")}
            if saved is not None and encode_json(saved) != encode_json(fixed):
                raise ValueError("Host deployment or coordinator differs from its original launch identity.")
            if saved is None:
                with manifest.open("xb") as stream:
                    os.chmod(manifest, 0o600)
                    stream.write(encode_json(fixed))
                    stream.flush()
                    os.fsync(stream.fileno())
            with database(store) as db:
                environment = fixed_definition(db, environment_version, "Environment")["spec"]
                interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
            if environment["mode"] != "create" or len(interface["operations"]) != 1 or interface["events"]:
                raise ValueError("The batch host supports one operation, create mode and no business events.")
            operation, contract = next(iter(interface["operations"].items()))
            if contract["call_mode"] not in ("proactive", "both"):
                raise ValueError("The batch Adapter requires a proactive operation.")
            self._options = {"state_dir": str(self.state_dir / "provider"), "deployment": self.deployment,
                "coordinator_id": coordinator_id, "operation": operation, "arguments_schema": contract["arguments_schema"],
                "result_schema": contract["result_schema"], "initialization_schema": self.resolution["initialization_schema"],
                "config": environment["config"]}
            self._broker_factory = broker_factory
            self._temporary = tempfile.TemporaryDirectory(prefix="run-", dir=self.state_dir)
            working = Path(self._temporary.name)
            source = materialize_resource(store, self.resolution["program"]["source"], working / "source")
            runtime = materialize_resource(store, self.resolution["runtime_source"], working / "runtime")
            (working / "tmp").mkdir(mode=0o700)
            command = list(self.resolution["program"]["command"])
            command[0] = self.resolution["interpreter"]["path"]
            parent, child = socket.socketpair()
            self._peer = Peer(parent, self._handle)
            env = {"PATH": str(Path(command[0]).parent) + os.pathsep + "/usr/bin:/bin", "LANG": "C.UTF-8",
                   "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(source) + os.pathsep + str(runtime),
                   "TMPDIR": str(working / "tmp"), "OPTPILOT_BATCH_PRIVATE_FD": str(child.fileno()),
                   "OPTPILOT_BATCH_LOCK_FD": str(self._lock_fd)}
            try:
                self.process = subprocess.Popen(command, cwd=source, env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, close_fds=True,
                    pass_fds=(child.fileno(), self._lock_fd))
            finally:
                child.close()
            deadline = time.monotonic() + startup_timeout
            while not self._ready.wait(min(0.05, max(0, deadline - time.monotonic()))):
                if self.process.poll() is not None or self._peer.closed.is_set() or time.monotonic() >= deadline:
                    raise RuntimeError("Declared batch Adapter did not complete its private startup handshake.")
            if self._ready_value is None:
                raise RuntimeError("Declared batch Adapter exited before private startup completed.")
        except BaseException:
            self.close()
            raise

    def _validate_resolution(self, deployment, python_executable):
        value = self.resolution
        if set(value) != {"format", "environment_version", "configuration", "program", "runtime_source", "interpreter", "initialization_schema"}:
            raise ValueError("Malformed batch host resolution.")
        _validator(value["initialization_schema"])
        with database(self.store) as db:
            program = fixed_definition(db, self.environment_version, "Environment")["spec"]["implementation"]
        if (value["format"] != "optpilot.batch-adapter-host.v1" or value["environment_version"] != self.environment_version
            or encode_json(value["configuration"]) != encode_json(deployment) or encode_json(value["program"]) != encode_json(program)
            or encode_json(value["interpreter"]) != encode_json(_python_identity(python_executable))):
            raise ValueError("Batch host resolution differs from the fixed Environment or current Python runtime.")
        for resource in (program["source"], value["runtime_source"]):
            read_directory(self.store, resource)
        command = program["command"]
        if (not command or not all(isinstance(item, str) and "\0" not in item for item in command)
            or command[0] not in ("python", "python3", value["interpreter"]["path"])):
            raise ValueError("The current batch host accepts only an explicit configured Python command.")
        # Only simple flags with no following operands are supported, so an
        # option operand cannot hide a later -E/-I and bypass fixed imports.
        index = 1
        while index < len(command) and command[index].startswith("-") and command[index] not in ("-c", "-m", "--"):
            if command[index] not in ("-u", "-B", "-s", "-b", "-bb", "-O", "-OO", "-q"):
                raise ValueError("Python flags bypassing or changing the fixed batch runtime are unsupported.")
            index += 1
        if index < len(command) and command[index] == "--":
            index += 1
        if index >= len(command):
            raise ValueError("The batch host requires a declared Python entrypoint.")
        if command[index] in ("-c", "-m"):
            if index + 1 >= len(command) or not command[index + 1]:
                raise ValueError("The batch host requires the declared module or code.")
        else:
            script = Path(command[index])
            manifest = read_directory(self.store, program["source"])
            files = {item["path"] for item in manifest["entries"] if item["kind"] == "file"}
            if script.is_absolute() or ".." in script.parts or script.as_posix() not in files:
                raise ValueError("The batch Python script must be a file in its fixed source directory.")

    def _handle(self, method, params):
        if method == "bootstrap" and params is None:
            return _copy(self._options)
        if method == "ready":
            if not isinstance(params, dict) or set(params) != {"provider_id", "methods"}:
                raise ValueError("Malformed private provider announcement.")
            text(params["provider_id"], "provider_id")
            methods = {name: AdapterMethod(**contract) for name, contract in params["methods"].items()}
            if set(methods) != {"describe", "open", "poll", "set_access", "submit_call", "inspect_call", "cancel_call", "close"}:
                raise ValueError("Provider did not announce the fixed batch method set.")
            if self._ready_value is not None:
                if encode_json(self._ready_value) != encode_json(params):
                    raise ValueError("Provider identity changed during bootstrap.")
            else:
                self.provider_id, self.methods = params["provider_id"], methods
                self._broker = self._broker_factory(self.provider_id, _copy(self.deployment))
                self._ready_value = _copy(params)
                self._ready.set()
            return None
        if self._broker is None:
            raise ValueError("Broker is unavailable before fixed provider startup.")
        if method in ("broker.submit", "broker.inspect"):
            return getattr(self._broker, method.split(".")[1])(params)
        if method == "broker.cancel" and isinstance(params, dict) and set(params) == {"intent", "cancel_id"}:
            return self._broker.cancel(params["intent"], params["cancel_id"])
        raise ValueError("Unsupported private broker request.")

    def session_metadata(self, connection_id, *, timeout=30):
        return self._peer.call("metadata", text(connection_id, "connection_id"), timeout=timeout)

    def acknowledge(self, receipt, *, timeout=30):
        """Send only a receipt already reconstructed from committed Core polls."""
        return self._peer.call("acknowledge", receipt, timeout=timeout)

    def attach(self, **kwargs):
        """Give the actual public process streams exclusively to AdapterRuntime."""
        if self._runtime is not None or self._closed:
            raise ValueError("This host already has a transport or has closed.")
        self._runtime = AdapterRuntime.from_process(self.store, self.process,
            environment_version=self.environment_version, provider_id=self.provider_id,
            deployment=self.deployment, methods=self.methods, **kwargs)
        return self._runtime

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._runtime is not None:
            self._runtime.close()
        if self._peer is not None:
            self._peer.close()
        if self.process is not None:
            for stream in (self.process.stdin,):
                if stream is not None:
                    stream.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            for stream in (self.process.stdout, self.process.stderr):
                if stream is not None:
                    stream.close()
        if self._peer is not None:
            self._peer.join()
        if self._temporary is not None:
            self._temporary.cleanup()
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


__all__ = ["BatchAdapterHost", "freeze_batch_adapter_program", "resolve_batch_host"]
