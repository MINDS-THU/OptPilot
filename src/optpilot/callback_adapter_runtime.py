"""Launch the exact declared callback simulation ProgramRef.

This is a trusted POSIX host, not a sandbox or an Execution Backend. It records
launch identity, owns the provider subprocess, and gives AdapterRuntime its
actual public stdio. Only the inherited private socket carries metadata/bootstrap
operations. No Core store handle, resolved credential, or Backend socket is sent
to the provider. The trusted model keeps all business state in its private journal.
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
from ._callback_receipts import ACKNOWLEDGE_V2_CAPABILITY, ACKNOWLEDGE_V2_ENV
from ._evaluation_store import fixed_definition, text
from ._experiment_store import database
from .adapter_runtime import AdapterRuntime
from .definition_resources import freeze_directory, materialize_resource, read_directory
from .sdk.protocol import _validator, decode_json, encode_json


def _callback_path(executable):
    # On macOS, native runtimes such as MuJoCo query the CPU with sysctl.
    # Keep the provider independent of the caller's PATH.
    directories = [str(Path(executable).parent), "/usr/bin", "/bin"]
    if sys.platform == "darwin":
        directories.append("/usr/sbin")
    return os.pathsep.join(directories)


def _copy(value):
    return decode_json(encode_json(value))


def _python_identity(executable):
    path = Path(executable).expanduser().absolute()
    # The initial trusted host deliberately uses its own installed Python and
    # dependencies, with their versions fixed before any provider process runs.
    if path != Path(sys.executable).absolute():
        raise ValueError("The callback host currently requires the configured Core Python executable.")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "version": sys.version, "prefix": sys.prefix,
            "dependencies": dict(sorted((item.metadata["Name"], item.version)
                                        for item in importlib.metadata.distributions() if item.metadata["Name"]))}


def freeze_callback_runtime(store):
    """Freeze actual trusted host/SDK modules; the Environment supplies its entrypoint."""
    with tempfile.TemporaryDirectory(prefix="optpilot-callback-source-") as directory:
        root, source = Path(directory), Path(__file__).parent
        for path in source.rglob("*"):
            if path.is_file() and path.suffix in (".py", ".json", ".sql") and "__pycache__" not in path.parts:
                target = root / "optpilot" / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
                target.chmod(0o644)
        resource = freeze_directory(store, root)
    return resource


def resolve_callback_host(store, environment_version, *, deployment, initialization_schema=None, python_executable=sys.executable):
    """Freeze the actual host sources and Python identity before process launch.

    Save/reuse the returned value as CallbackAdapterHost.resolution. Changing any
    fixed field cannot silently adopt an existing provider or method journal.
    deployment is trusted configuration provenance, never resolved credentials.
    """
    if not isinstance(deployment, dict):
        raise ValueError("deployment must be a fixed JSON object.")
    with database(store) as db:
        program = fixed_definition(db, environment_version, "Environment")["spec"]["implementation"]
    from ._simcraft_registration import callback_schema

    interpreter = _python_identity(python_executable)
    initialization_schema = callback_schema(store, environment_version, python_executable, initialization_schema)
    runtime = freeze_callback_runtime(store)
    initial = _validator({"type": "null"} if initialization_schema is None else initialization_schema).schema
    return {"format": "optpilot.callback-adapter-host.v1", "environment_version": environment_version,
            "configuration": _copy(deployment), "program": program, "runtime_source": runtime,
            "interpreter": interpreter, "initialization_schema": initial}


class CallbackAdapterHost:
    """An actual declared ProgramRef subprocess plus authenticated metadata/receipt RPC.

    The model state and simulation actions reside in its durable provider. A host
    restart relaunches only the declared provider; original calls and simulation
    time remain unchanged. No native execution broker is exposed.
    close() closes transport and waits/reaps this process, without cancelling any
    business execution. Use the public close Adapter method for logical control.
    """

    def __init__(self, store, environment_version, *, state_dir, deployment, coordinator_id,
                 resolution=None, initialization_schema=None, python_executable=sys.executable, startup_timeout=30,
                 simcraft_decisions=None):
        self._simcraft_decisions = simcraft_decisions
        if os.name != "posix":
            raise NotImplementedError("The callback Adapter host requires inherited POSIX sockets and locks.")
        import fcntl

        if not isinstance(deployment, dict):
            raise ValueError("A fixed deployment object is required.")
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
        self.supports_acknowledge_v2 = False
        try:
            self._lock_fd = os.open(self.state_dir / ".host.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("An original callback Adapter host still owns this provider directory.") from error
            manifest = self.state_dir / "launch.json"
            if manifest.is_symlink():
                raise ValueError("Host launch identity cannot be a symlink.")
            saved = decode_json(manifest.read_bytes()) if manifest.exists() else None
            if saved is None and (self.state_dir / "provider" / "callback.sqlite3").exists():
                raise ValueError("Host launch identity is missing; existing provider history cannot be adopted.")
            selected = resolution if resolution is not None else (saved["resolution"] if saved else
                resolve_callback_host(store, environment_version, deployment=deployment,
                                   initialization_schema=initialization_schema, python_executable=python_executable))
            self.resolution = _copy(selected)
            self._validate_resolution(deployment, python_executable)
            if initialization_schema is not None and encode_json(initialization_schema) != encode_json(self.resolution["initialization_schema"]):
                raise ValueError("Initialization schema differs from the fixed host resolution.")
            self.deployment = _copy(self.resolution)
            self.coordinator_id = text(coordinator_id, "coordinator_id")
            fixed = {"resolution": self.resolution, "coordinator_id": self.coordinator_id}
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
            if environment["mode"] != "create":
                raise ValueError("The callback host supports independent create-mode simulations.")
            self._options = {"state_dir": str(self.state_dir / "provider"), "deployment": self.deployment,
                "coordinator_id": coordinator_id, "interface": interface,
                "initialization_schema": self.resolution["initialization_schema"], "config": environment["config"]}
            if simcraft_decisions is not None:
                if (deployment.get("simcraft_decisions") != "trusted-synchronous-v1"
                        or not callable(simcraft_decisions)):
                    raise ValueError("The SimCraft handler must be explicitly selected by the trusted controller.")
                self._options["simcraft_decisions"] = True
            self._temporary = tempfile.TemporaryDirectory(prefix="run-", dir=self.state_dir)
            working = Path(self._temporary.name)
            source = materialize_resource(store, self.resolution["program"]["source"], working / "source")
            runtime = materialize_resource(store, self.resolution["runtime_source"], working / "runtime")
            (working / "tmp").mkdir(mode=0o700)
            command = list(self.resolution["program"]["command"])
            command[0] = self.resolution["interpreter"]["path"]
            parent, child = socket.socketpair()
            self._peer = Peer(parent, self._handle)
            env = {"PATH": _callback_path(command[0]), "LANG": "C.UTF-8",
                   "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(source) + os.pathsep + str(runtime),
                   "TMPDIR": str(working / "tmp"), "OPTPILOT_BATCH_PRIVATE_FD": str(child.fileno()),
                   "OPTPILOT_BATCH_LOCK_FD": str(self._lock_fd), ACKNOWLEDGE_V2_ENV: "1"}
            try:
                self.process = subprocess.Popen(command, cwd=source, env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, close_fds=True,
                    pass_fds=(child.fileno(), self._lock_fd))
            finally:
                child.close()
            deadline = time.monotonic() + startup_timeout
            while not self._ready.wait(min(0.05, max(0, deadline - time.monotonic()))):
                if self.process.poll() is not None or self._peer.closed.is_set() or time.monotonic() >= deadline:
                    raise RuntimeError("Declared callback Adapter did not complete its private startup handshake.")
            if self._ready_value is None:
                raise RuntimeError("Declared callback Adapter exited before private startup completed.")
        except BaseException:
            self.close()
            raise

    def _validate_resolution(self, deployment, python_executable):
        value = self.resolution
        if set(value) != {"format", "environment_version", "configuration", "program", "runtime_source", "interpreter", "initialization_schema"}:
            raise ValueError("Malformed callback host resolution.")
        _validator(value["initialization_schema"])
        with database(self.store) as db:
            program = fixed_definition(db, self.environment_version, "Environment")["spec"]["implementation"]
        if (value["format"] != "optpilot.callback-adapter-host.v1" or value["environment_version"] != self.environment_version
            or encode_json(value["configuration"]) != encode_json(deployment) or encode_json(value["program"]) != encode_json(program)
            or encode_json(value["interpreter"]) != encode_json(_python_identity(python_executable))):
            raise ValueError("Batch host resolution differs from the fixed Environment or current Python runtime.")
        for resource in (program["source"], value["runtime_source"]):
            read_directory(self.store, resource)
        command = program["command"]
        if (not command or not all(isinstance(item, str) and "\0" not in item for item in command)
            or command[0] not in ("python", "python3", value["interpreter"]["path"])):
            raise ValueError("The current callback host accepts only an explicit configured Python command.")
        # Only simple flags with no following operands are supported, so an
        # option operand cannot hide a later -E/-I and bypass fixed imports.
        index = 1
        while index < len(command) and command[index].startswith("-") and command[index] not in ("-c", "-m", "--"):
            if command[index] not in ("-u", "-B", "-s", "-b", "-bb", "-O", "-OO", "-q"):
                raise ValueError("Python flags bypassing or changing the fixed callback runtime are unsupported.")
            index += 1
        if index < len(command) and command[index] == "--":
            index += 1
        if index >= len(command):
            raise ValueError("The callback host requires a declared Python entrypoint.")
        if command[index] in ("-c", "-m"):
            if index + 1 >= len(command) or not command[index + 1]:
                raise ValueError("The callback host requires the declared module or code.")
        else:
            script = Path(command[index])
            manifest = read_directory(self.store, program["source"])
            files = {item["path"] for item in manifest["entries"] if item["kind"] == "file"}
            if script.is_absolute() or ".." in script.parts or script.as_posix() not in files:
                raise ValueError("The callback Python script must be a file in its fixed source directory.")

    def _handle(self, method, params):
        if method == "bootstrap" and params is None:
            return _copy(self._options)
        if method == "simcraft_decision" and getattr(self, "_simcraft_decisions", None) is not None:
            return self._simcraft_decisions(params)
        if method == "ready":
            if (not isinstance(params, dict) or set(params) not in (
                    {"provider_id", "methods"}, {"provider_id", "methods", "capabilities"})
                    or ("capabilities" in params and params["capabilities"] != [ACKNOWLEDGE_V2_CAPABILITY])):
                raise ValueError("Malformed private provider announcement.")
            text(params["provider_id"], "provider_id")
            methods = {name: AdapterMethod(**contract) for name, contract in params["methods"].items()}
            if set(methods) != {"describe", "open", "poll", "set_access", "submit_call", "inspect_call", "cancel_call", "close", "advance"}:
                raise ValueError("Provider did not announce the fixed callback method set.")
            if self._ready_value is not None:
                if encode_json(self._ready_value) != encode_json(params):
                    raise ValueError("Provider identity changed during bootstrap.")
            else:
                self.provider_id, self.methods = params["provider_id"], methods
                self.supports_acknowledge_v2 = "capabilities" in params
                self._ready_value = _copy(params)
                self._ready.set()
            return None
        raise ValueError("Unsupported private callback host request.")

    def session_metadata(self, connection_id, *, timeout=30):
        return self._peer.call("metadata", text(connection_id, "connection_id"), timeout=timeout)

    def source_metadata(self, connection_id, message_ids, *, timeout=30):
        """Read native callback associations without extending the public wire."""
        return self._peer.call("sources", {"connection_id": text(connection_id, "connection_id"),
                                          "message_ids": list(message_ids)}, timeout=timeout)

    def acknowledge(self, receipt, *, timeout=30):
        """Send only a receipt already reconstructed from committed Core polls."""
        return self._peer.call("acknowledge", receipt, timeout=timeout)

    def acknowledge_v2(self, receipt, *, timeout=30):
        if not self.supports_acknowledge_v2:
            raise ValueError("The fixed Callback host did not negotiate compact receipts.")
        return self._peer.call(ACKNOWLEDGE_V2_CAPABILITY, receipt, timeout=timeout)

    def acknowledgement_status(self, connection_id, *, timeout=30):
        if not self.supports_acknowledge_v2:
            raise ValueError("The fixed Callback host did not negotiate compact receipts.")
        return self._peer.call("acknowledgement_status", text(connection_id, "connection_id"), timeout=timeout)

    def attach(self, **kwargs):
        """Give the actual public process streams exclusively to AdapterRuntime."""
        if self._runtime is not None or self._closed:
            raise ValueError("This host already has a transport or has closed.")
        self._runtime = AdapterRuntime.from_process(self.store, self.process,
            environment_version=self.environment_version, provider_id=self.provider_id,
            deployment=self.deployment, methods=self.methods, **kwargs)
        return self._runtime

    def connect_transport(self, store, environment_version):
        """Reuse an existing attached provider after checking the connect Environment."""
        if self._closed or self._runtime is None or Path(store).resolve() != Path(self.store).resolve():
            raise ValueError("Shared callback connect requires this store's active attached host.")
        self._runtime.authorize_connect_environment(environment_version)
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


__all__ = ["CallbackAdapterHost", "freeze_callback_runtime", "resolve_callback_host"]
