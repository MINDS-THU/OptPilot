"""Durable, local Docker Execution Backend for fixed batch programs.

The provider owns a POSIX-local journal and immutable staging directory. Its
trusted root guardian drops the actual program to uid/gid 65532 with no usable
capabilities. The Docker daemon and selected fixed image are operator-trusted.
This is not a remote backend, general Adapter SDK, or Evaluation executor.

No image is pulled, built, or removed. Containers persist for reconciliation;
operators retain authority over later evidence retention and cleanup. A lost
start response never causes a second start, even when Docker reports 'created'.
A native Engine start can be attempted again when authentication failed before
its durable dispatch gate.
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from threading import Lock
from time import time

from jsonschema import ValidationError

from ._content_identity import BlobRef, request_digest
from ._backend_source import freeze_backend_source
from ._worker_process import run_process
from ._docker_execution_contract import (
    ALL_CONFIG_SCHEMA, CONFIG_SCHEMA, COUNT_CONFIG_SCHEMA, COUNT_REQUEST_SCHEMA, EXECUTION_COUNT_METER,
    FORMAT, HARD_CONFIG_SCHEMA, INPUT_SCHEMA, MAX_JSON, REQUEST_SCHEMA, RESULT_SCHEMA, RPC_CONFIG_SCHEMA,
    checked, engine_config_schema, execution_limits, finite_deadline, hard_deadline_value, hard_request_schema,
    score_config_schema, score_request_schema,
)
from ._docker_execution_clock import (
    HARD_STOP_MARGIN_SECONDS, HARD_WALL_TIME_IMAGES, native_clock_basis, terminal_deadline_evidence,
)
from ._docker_execution_journal import Journal, SubmissionConflict, evidence_json
from ._docker_execution_resources import capture, snapshot, stage, staged_request_bytes
from ._native_docker_engine import DockerEngineCreateNotDispatched, DockerEngineStartNotDispatched, NativeDockerEngine
from .sdk.protocol import decode_json, encode_json


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _local_docker_endpoint(backend):
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint:
        context = os.environ.get("DOCKER_CONTEXT")
        if not context:
            output = backend._command(["context", "show"], endpoint=False, maximum=4096)
            if output.returncode:
                raise OSError("Docker context is unavailable.")
            context = output.stdout.decode("utf-8").strip()
        records = backend._json_command(["context", "inspect", context], endpoint=False)
        endpoint = records[0]["Endpoints"]["docker"]["Host"]
    if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
        raise ValueError("Only a local Unix Docker endpoint is supported.")
    socket_path = Path(endpoint[7:])
    if not socket_path.is_absolute() or not stat.S_ISSOCK(socket_path.stat().st_mode):
        raise ValueError("Docker endpoint must be an existing local Unix socket.")
    backend._endpoint = endpoint
    return endpoint


def _validate_docker_image(image, image_id):
    if image.get("Id") != image_id or image.get("Os") != "linux":
        raise ValueError("The fixed local Linux image is unavailable.")
    if image.get("Config", {}).get("Volumes"):
        raise ValueError("Images declaring implicit volumes are unsupported.")
    return image


def _connect_docker_cli(backend):
    """Bind the CLI authority shared by Function and Candidate providers."""
    endpoint = _local_docker_endpoint(backend)
    info = backend._json_command(["info", "--format", '{"id":{{json .ID}},"os":{{json .OSType}}}'])
    if not isinstance(info, dict) or info.get("os") != "linux":
        raise ValueError("The execution sandbox requires a Linux Docker daemon.")
    authority = info.get("id")
    if not isinstance(authority, str) or not authority:
        raise ValueError("The Docker daemon identity could not be confirmed.")
    backend.journal.endpoint({"endpoint": endpoint, "daemon_id": authority})
    image_id = backend.config["image_id"]
    return _validate_docker_image(backend._json_command(["image", "inspect", image_id])[0], image_id)


class DockerExecutionBackend:
    """One fixed local deployment. resource_store is trusted, never a child mount.

    timeout_seconds caps the guardian's child runtime. An optional admission
    deadline gates create/start. The hard_wall_time option enables explicit
    qualification diagnostics only: production hard enforcement is unavailable,
    including on native Linux. The private watchdog remains experimental.
    """

    def __init__(self, state_dir, *, resource_store, image_id, docker_command="docker",
                 timeout_seconds=30, max_output_bytes=65536, meter_execution_count=False, hard_wall_time=False,
                 enable_score_inputs=False, native_engine_reads=False):
        if os.name != "posix":
            raise NotImplementedError("Local Docker execution currently requires POSIX.")
        self.directory = Path(state_dir).expanduser().absolute()
        self.resource_store = Path(resource_store).expanduser().absolute()
        self.executable = shutil.which(docker_command) or str(Path(docker_command).expanduser().absolute())
        if type(meter_execution_count) is not bool:
            raise ValueError("meter_execution_count must be a boolean.")
        if type(hard_wall_time) is not bool:
            raise ValueError("hard_wall_time must be a boolean.")
        if type(enable_score_inputs) is not bool:
            raise ValueError("enable_score_inputs must be a boolean.")
        if type(native_engine_reads) is not bool:
            raise ValueError("native_engine_reads must be a boolean.")
        self._meter_execution_count = meter_execution_count
        self._hard_wall_time = hard_wall_time
        self._enable_score_inputs = enable_score_inputs
        self._config_schema = COUNT_CONFIG_SCHEMA if meter_execution_count else CONFIG_SCHEMA
        self._request_schema = COUNT_REQUEST_SCHEMA if meter_execution_count else REQUEST_SCHEMA
        if enable_score_inputs:
            self._request_schema = score_request_schema(self._request_schema)
        if hard_wall_time:
            self._config_schema = ALL_CONFIG_SCHEMA if meter_execution_count else HARD_CONFIG_SCHEMA
            self._request_schema = hard_request_schema(self._request_schema, native=native_engine_reads)
        if enable_score_inputs:
            self._config_schema = score_config_schema(self._config_schema)
        if native_engine_reads:
            self._config_schema = engine_config_schema(self._config_schema)
        config = {"state_dir": str(self.directory), "resource_store": str(self.resource_store),
                  "image_id": image_id, "docker_command": self.executable,
                  "timeout_seconds": timeout_seconds, "max_output_bytes": max_output_bytes}
        if meter_execution_count:
            config["meter_execution_count"] = True
        if hard_wall_time:
            config["hard_wall_time"] = True
        if enable_score_inputs:
            config["enable_score_inputs"] = True
        if native_engine_reads:
            config["native_engine_reads"] = True
        self.config = checked(config, self._config_schema)
        if any(character in str(self.directory) for character in (",", "\n", "\r")):
            raise ValueError("Docker staging path cannot contain a comma or newline.")
        self.worker = Path(__file__).with_name("_docker_execution_worker.py").read_bytes()
        self.watchdog = Path(__file__).with_name("_docker_execution_watchdog.py").read_bytes()
        self.procedure_worker = Path(__file__).with_name("_docker_execution_procedure.py").read_bytes()
        self.worker_ref = {"class": "File", "ref": str(BlobRef.from_bytes(self.worker))}
        sources = sorted(Path(__file__).parent.glob("_docker_execution_*.py")) + [Path(__file__)]
        if native_engine_reads:
            sources.append(Path(__file__).with_name("_native_docker_engine.py"))
        self.implementation = "docker-implementation:sha256:" + hashlib.sha256(
            b"".join(path.name.encode() + b"\0" + path.read_bytes() for path in sources)).hexdigest()
        fixed = {"config": self.config, "implementation": self.implementation}
        self.journal = Journal(self.directory, fixed, compress_inspections=native_engine_reads)
        self.backend_id = self.journal.identity
        self._endpoint = None
        self._engine_reader = None
        self._engine_lock = Lock() if native_engine_reads else None
        self._jobs = self.directory / "jobs"
        self._jobs.mkdir(mode=0o700, exist_ok=True)
        if self._jobs.is_symlink():
            raise ValueError("Provider jobs require an ordinary private directory.")

    def _command(self, arguments, *, endpoint=True, timeout=10, maximum=MAX_JSON, _verify_engine=True, input=b""):
        command, environment = self._cli_command(arguments, endpoint=endpoint, _verify_engine=_verify_engine)
        return run_process(command, timeout=timeout, env=environment, input=input,
                           stdout_limit=maximum, stderr_limit=65536)

    def _cli_command(self, arguments, *, endpoint=True, _verify_engine=True):
        # Only the Docker client sees the operator's HOME/config. No ambient
        # environment or host descriptor is forwarded into the container.
        environment = {"PATH": os.defpath, "HOME": str(Path.home())}
        if os.environ.get("DOCKER_CONFIG"):
            environment["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
        command = [self.executable]
        if endpoint:
            if self._endpoint is None or (_verify_engine and self._engine_lock is not None and self._engine_reader is None):
                self._connect()
            target = self._endpoint
            if _verify_engine and self._engine_reader is not None:
                endpoint = self.journal.endpoint_identity()
                self._assert_engine_identity(self._engine_reader, {
                    "endpoint": endpoint["resolved_endpoint"], "daemon_id": endpoint["daemon_id"],
                    "server_version": endpoint["server_version"],
                    "server_api_version": endpoint["server_api_version"], "api_version": endpoint["api_version"]})
                target = endpoint["endpoint"]
            command += ["--host", target]
        return command + list(arguments), environment

    def _json_command(self, arguments, **kwargs):
        output = self._command(arguments, **kwargs)
        if output.returncode:
            raise OSError("Docker could not confirm the requested record.")
        return decode_json(output.stdout, max_bytes=MAX_JSON)

    def _connect(self):
        if self._engine_lock is None:
            return _connect_docker_cli(self)
        with self._engine_lock:
            if self._engine_reader is not None:
                endpoint = self.journal.endpoint_identity()
                self._assert_engine_identity(self._engine_reader, {
                    "endpoint": endpoint["resolved_endpoint"], "daemon_id": endpoint["daemon_id"],
                    "server_version": endpoint["server_version"],
                    "server_api_version": endpoint["server_api_version"], "api_version": endpoint["api_version"]})
                return self._validate_image(self._engine_reader.inspect_image(self.config["image_id"]))
            return self._connect_fresh()

    def _assert_engine_identity(self, reader, expected):
        try:
            identity = reader.identity()
            actual = {key: getattr(identity, key) for key in expected}
            if actual != expected:
                raise SubmissionConflict("The original Docker Engine/API identity has changed.")
        except BaseException:
            reader.close()
            if self._engine_reader is reader:
                self._engine_reader = None
            raise

    def _connect_fresh(self):
        endpoint = _local_docker_endpoint(self)
        old = self.journal.endpoint_identity()
        if old is not None:
            if old.get("endpoint") != endpoint:
                raise SubmissionConflict("The original Docker endpoint has changed.")
            reader = NativeDockerEngine(endpoint, expected_daemon_id=old["daemon_id"],
                expected_server_version=old["server_version"], max_json_bytes=MAX_JSON)
            try:
                identity = reader.identity()
                if {key: getattr(identity, key) for key in
                        ("endpoint", "daemon_id", "server_version", "server_api_version", "api_version")} != {
                            "endpoint": old["resolved_endpoint"], "daemon_id": old["daemon_id"],
                            "server_version": old["server_version"], "server_api_version": old["server_api_version"],
                            "api_version": old["api_version"]}:
                    raise SubmissionConflict("The original Docker Engine/API identity has changed.")
                image = self._validate_image(reader.inspect_image(self.config["image_id"]))
                self._engine_reader = reader
                return image
            except BaseException:
                reader.close()
                raise
        # Bootstrap the pinned daemon ID through the reviewed Docker CLI.
        fields = '{"id":{{json .ID}},"os":{{json .OSType}},"version":{{json .ServerVersion}}}'
        info = self._json_command(["info", "--format", fields], _verify_engine=False)
        if not isinstance(info, dict) or info.get("os") != "linux":
            raise ValueError("The execution sandbox requires a Linux Docker daemon.")
        authority = info.get("id")
        if not isinstance(authority, str) or not authority:
            raise ValueError("The Docker daemon identity could not be confirmed.")
        endpoint_record = {"endpoint": endpoint, "daemon_id": authority}
        if not isinstance(info.get("version"), str) or not info["version"]:
            raise ValueError("The Docker server version could not be confirmed.")
        reader = NativeDockerEngine(endpoint, expected_daemon_id=authority, expected_server_version=info["version"],
                                    max_json_bytes=MAX_JSON)
        try:
            identity = reader.identity()
            image = self._validate_image(reader.inspect_image(self.config["image_id"]))
            self.journal.endpoint({**endpoint_record, "resolved_endpoint": identity.endpoint,
                                   "server_version": identity.server_version, "server_api_version": identity.server_api_version,
                                   "api_version": identity.api_version})
        except BaseException:
            reader.close()
            raise
        self._engine_reader = reader
        return image

    def _validate_image(self, image):
        return _validate_docker_image(image, self.config["image_id"])

    def describe(self):
        meters = {"wall_time_seconds": {"unit": "seconds", "enforcement": []}}
        if self._meter_execution_count:
            meters[EXECUTION_COUNT_METER] = {"unit": "executions", "enforcement": ["admission", "hard"]}
        return checked({"backend_id": self.backend_id, "config_schema": self._config_schema,
                        "input_schema": INPUT_SCHEMA, "request_schema": self._request_schema,
                        "result_schema": RESULT_SCHEMA, "tools": {}, "meters": meters}, {})

    def open(self, config=None, credentials=None):
        if credentials not in (None, {}):
            raise ValueError("This local backend accepts no credentials.")
        schema = engine_config_schema(ALL_CONFIG_SCHEMA) if self._engine_lock is not None else ALL_CONFIG_SCHEMA
        if config is not None and checked(config, schema) != self.config:
            raise SubmissionConflict("Backend connection configuration differs.")
        # open establishes identity/format; prepare reports operational readiness.
        return self.describe()

    def _hard_clock_basis(self):
        if self._endpoint is None:
            self._connect()
        basis = native_clock_basis(self._endpoint)
        machine = HARD_WALL_TIME_IMAGES.get(self.config["image_id"])
        if machine is None or os.uname().machine != machine:
            raise ValueError("Hard wall-time is unqualified for this fixed image or host architecture.")
        return basis

    def _qualified_hard_clock_basis(self):
        """Fail closed until a native stop independent of Python is qualified.

        Clock identity alone cannot prove guaranteed sandbox termination. The
        native PID 1 alarm is mechanism-tested separately. Qualification also
        needs evidence for this daemon, kernel scheduling, suspend/resume and
        teardown until the original execution is confirmed terminal.
        """
        self._hard_clock_basis()
        raise ValueError("Hard wall-time qualification is unavailable: the experimental watchdog "
                         "does not provide an independently qualified native stop.")

    def binding(self, store):
        """Freeze runnable actual Core source, including this CLI and guardian.

        The trusted controller Python must have the Core's declared dependencies.
        The command executes the frozen package from its source directory.
        """
        reference = freeze_backend_source(store, Path(__file__).parent, include_file_symlinks=True)
        return {"adapter": {"source": reference,
                            "command": [sys.executable, "-m", "optpilot.docker_execution_backend"],
                            "options_schema": {"type": "null"}}, "config": dict(self.config), "credentials": {}}

    def prepare(self, input, limits=None):
        return self._prepare(input, limits, score=False)

    def prepare_score(self, input, limits=None):
        """Prepare the trusted local Score input for an opted-in Function provider."""
        return self._prepare(input, limits, score=self._enable_score_inputs)

    def _prepare(self, input, limits, *, score):
        versions = [self.implementation, self.worker_ref["ref"]]
        try:
            deadline, hard_deadline, count_limits = execution_limits(
                limits, meter_execution_count=self._meter_execution_count, hard_wall_time=self._hard_wall_time)
            if deadline is not None and time() >= deadline:
                raise ValueError("The wall-time admission deadline has passed.")
            if hard_deadline is not None and time() >= hard_deadline - HARD_STOP_MARGIN_SECONDS:
                raise ValueError("The hard deadline leaves no time for sandbox termination.")
        except ValueError as error:
            return {"ready": False, "issues": [str(error)], "estimates": {}, "versions": versions}
        try:
            source = checked(input, INPUT_SCHEMA)
            if not source["command"][0]:
                raise ValueError("The executable must be nonempty.")
            clock_basis = None
            try:
                self._connect()
                if hard_deadline is not None:
                    clock_basis = self._qualified_hard_clock_basis()
            except ValueError as error:
                if hard_deadline is not None:
                    return {"ready": False, "issues": [str(error)], "estimates": {}, "versions": versions}
                raise
            versions.append(self.config["image_id"])
            references = [source["source"], *source["resources"]]
            versions.extend(reference["ref"] for reference in references)
            request = {"format": FORMAT, "backend_id": self.backend_id, "image_id": self.config["image_id"],
                       "implementation": self.implementation, "worker_version": self.worker_ref,
                       "input": source, "timeout_seconds": self.config["timeout_seconds"],
                       "max_output_bytes": self.config["max_output_bytes"]}
            if deadline is not None:
                request["deadline"] = deadline
            if hard_deadline is not None:
                request.update(hard_deadline=hard_deadline, hard_clock=clock_basis)
                if self._engine_lock is not None:
                    request["host_guard"] = "pid1-usr1.v1"
            if count_limits:
                request["execution_count_limits"] = count_limits
            if score:
                request["stdin_profile"] = "score"
            request = checked(request, self._request_schema)
            staged_request_bytes(request)
            capture(self.resource_store, references)
            estimates = {EXECUTION_COUNT_METER: 1} if self._meter_execution_count else {}
            return {"ready": True, "issues": [], "request": request,
                    "estimates": estimates, "versions": list(dict.fromkeys(versions))}
        except (OSError, ValueError, KeyError, IndexError, TypeError, TimeoutError, ValidationError):
            return {"ready": False, "issues": ["Fixed image, local engine, resources or isolation requirements unavailable."],
                    "estimates": {}, "versions": versions}

    def _request(self, request):
        request = checked(request, self._request_schema)
        fixed = {"backend_id": self.backend_id, "image_id": self.config["image_id"],
                 "implementation": self.implementation, "worker_version": self.worker_ref,
                 "timeout_seconds": self.config["timeout_seconds"],
                 "max_output_bytes": self.config["max_output_bytes"]}
        if any(request[key] != value for key, value in fixed.items()):
            raise SubmissionConflict("Prepared native request belongs to another fixed deployment.")
        if not request["input"]["command"][0]:
            raise ValueError("The executable must be nonempty.")
        if "deadline" in request:
            finite_deadline(request["deadline"])
        if "hard_deadline" in request:
            hard_deadline_value(request["hard_deadline"])
            if self._qualified_hard_clock_basis() != request["hard_clock"]:
                raise SubmissionConflict("The prepared hard deadline no longer has the same clock basis.")
        return request

    def _name(self, submission):
        return "optpilot-exec-" + hashlib.sha256((self.backend_id + "\0" + submission).encode()).hexdigest()

    def _create(self, name, request):
        directory = self._jobs / name
        command = ["container", "create", "--name", name, "--pull", "never",
                   "--label", "optpilot.backend=" + self.backend_id,
                   "--label", "optpilot.request=" + request_digest(request),
                   "--read-only", "--network", "none", "--cap-drop", "ALL",
                   "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "KILL",
                   "--security-opt", "no-new-privileges", "--user", "0:0",
                   "--pids-limit", "64", "--memory", "268435456", "--cpus", "1", "--ipc", "private",
                   "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=16777216,mode=700,uid=65532,gid=65532",
                   "--workdir", "/optpilot/runtime", "--no-healthcheck",
                   "--log-driver", "local", "--log-opt", "max-size=16m", "--log-opt", "max-file=2",
                   "--entrypoint", "/usr/local/bin/python3"]
        if self._meter_execution_count or "hard_deadline" in request:
            command += ["--restart", "no"]
        for leaf in ("source", "runtime", "resources"):
            command += ["--mount", "type=bind,src=" + str(directory / leaf) + ",dst=/optpilot/" + leaf
                        + ",readonly,bind-recursive=disabled"]
        return command + [request["image_id"], "-I", "-B", "/optpilot/runtime/worker.py"]

    def _create_configuration(self, name, request):
        directory = self._jobs / name
        host = {
            "ReadonlyRootfs": True, "NetworkMode": "none", "CapDrop": ["ALL"],
            "CapAdd": ["SETUID", "SETGID", "KILL"], "SecurityOpt": ["no-new-privileges"],
            "PidsLimit": 64, "Memory": 268435456, "NanoCpus": 1000000000, "IpcMode": "private",
            "Tmpfs": {"/work": "rw,nosuid,nodev,noexec,size=16777216,mode=700,uid=65532,gid=65532"},
            "LogConfig": {"Type": "local", "Config": {"max-size": "16m", "max-file": "2"}},
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "Mounts": [
                {"Type": "bind", "Source": str(directory / leaf), "Target": "/optpilot/" + leaf,
                 "ReadOnly": True, "BindOptions": {"NonRecursive": True}}
                for leaf in ("source", "runtime", "resources")
            ],
        }
        return {
            "Image": request["image_id"], "User": "0:0", "WorkingDir": "/optpilot/runtime",
            "Entrypoint": ["/usr/local/bin/python3"], "Cmd": ["-I", "-B", "/optpilot/runtime/worker.py"],
            "Healthcheck": {"Test": ["NONE"]}, "AttachStdout": True, "AttachStderr": True,
            "AttachStdin": False, "OpenStdin": False, "Tty": False,
            "Labels": {"optpilot.backend": self.backend_id, "optpilot.request": request_digest(request)},
            "HostConfig": host,
        }

    def _inspect(self, name, request):
        if self._engine_lock is not None:
            if self._engine_reader is None:
                self._connect()
            native = self._engine_reader.inspect_container(name)
        else:
            native = self._json_command(["container", "inspect", name])[0]
        config, host = native["Config"], native["HostConfig"]
        labels = config.get("Labels") or {}
        if labels.get("optpilot.backend") != self.backend_id or labels.get("optpilot.request") != request_digest(request):
            raise SubmissionConflict("Native container ownership or immutable request differs.")
        if native.get("Image") != request["image_id"] or config.get("User") != "0:0":
            raise SubmissionConflict("Native container image or guardian identity differs.")
        if (not host.get("ReadonlyRootfs") or host.get("NetworkMode") != "none"
                or set(host.get("CapDrop") or []) != {"ALL"}
                or {value.removeprefix("CAP_") for value in host.get("CapAdd") or []} != {"SETUID", "SETGID", "KILL"}
                or set(host.get("SecurityOpt") or []) != {"no-new-privileges"}
                or host.get("Privileged") or host.get("PidMode") or host.get("AutoRemove")
                or host.get("Memory") != 268435456 or host.get("NanoCpus") != 1000000000
                or host.get("PidsLimit") != 64 or host.get("IpcMode") != "private"
                or host.get("Devices") or host.get("DeviceRequests") or host.get("Binds")
                or host.get("Tmpfs") != {"/work": "rw,nosuid,nodev,noexec,size=16777216,mode=700,uid=65532,gid=65532"}
                or host.get("LogConfig") != {"Type": "local", "Config": {"max-size": "16m", "max-file": "2"}}):
            raise SubmissionConflict("Native container isolation profile differs.")
        expected = {"/optpilot/" + leaf: str(self._jobs / self._name_from_native(native) / leaf)
                    for leaf in ("source", "runtime", "resources")}
        mounts = native.get("Mounts", [])
        if len(mounts) != 3 or any(mount.get("Type") != "bind" or mount.get("RW")
                                  or expected.get(mount["Destination"]) != mount["Source"] for mount in mounts):
            raise SubmissionConflict("Native container resource grants differ.")
        declared_mounts = host.get("Mounts") or []
        # Older API requests can be normalized by the daemon to include
        # ReadOnlyNonRecursive as well. Both options preserve the mount boundary.
        nonrecursive = ({"NonRecursive": True}, {"NonRecursive": True, "ReadOnlyNonRecursive": True})
        if len(declared_mounts) != 3 or any(mount.get("BindOptions") not in nonrecursive
                                          for mount in declared_mounts):
            raise SubmissionConflict("Recursive host mounts are forbidden.")
        if (config.get("Entrypoint") != ["/usr/local/bin/python3"]
                or config.get("Cmd") != ["-I", "-B", "/optpilot/runtime/worker.py"]
                or config.get("WorkingDir") != "/optpilot/runtime" or config.get("Tty")
                or config.get("Healthcheck") != {"Test": ["NONE"]}):
            raise SubmissionConflict("Native container guardian command differs.")
        if (self._meter_execution_count or "hard_deadline" in request) and (
                host.get("RestartPolicy", {}).get("Name") != "no" or native.get("RestartCount") != 0):
            raise SubmissionConflict("Native enforced execution requires a container with no restarts.")
        return native

    @staticmethod
    def _name_from_native(native):
        return native["Name"].lstrip("/")

    def _unknown(self, submission, job, reason):
        status = dict(job["status"])
        status["uncertainty"] = True
        status["native"] = {"reason": reason, "last_confirmed": job["status"]["native"]}
        # Do not replace last confirmed facts with recursively nested uncertainty.
        self.journal.save(submission, job, evidence={"reason": reason}, kind="unconfirmed")
        return status

    def _recorded_command(self, submission, job, arguments, kind):
        """Persist bounded native diagnostics after the already committed intent.

        Even a post-effect persistence failure cannot reset the intent phase or
        authorize replay. Recovery queries the original native identity.
        """
        output = self._command(arguments)
        evidence = {"returncode": output.returncode,
                    "stdout_base64": base64.b64encode(output.stdout).decode("ascii"),
                    "stderr_base64": base64.b64encode(output.stderr).decode("ascii"),
                    "stderr_bytes": output.stderr_bytes}
        self.journal.save(submission, job, evidence=evidence, kind=kind)
        return output

    def _deadline_rejection(self, submission, job, operation):
        """Record proven non-dispatch at a point owned by the submission lock."""
        request = job["request"]
        cutoffs = [(request["deadline"], request["deadline"], "admission")] if "deadline" in request else []
        if "hard_deadline" in request:
            cutoffs.append((request["hard_deadline"] - HARD_STOP_MARGIN_SECONDS, request["hard_deadline"], "hard"))
        if not cutoffs:
            return None
        cutoff, deadline, mode = min(cutoffs)
        observed_at = time()
        if observed_at < cutoff:
            return None
        evidence = {"reason": "deadline_expired", "deadline": deadline, "observed_at": observed_at,
                    "prevented": operation}
        if mode == "hard":
            evidence["enforcement"] = "hard"
        if job["container_id"] is not None:
            evidence["container_id"] = job["container_id"]
        state = {"status": "rejected", "uncertainty": False, "native": evidence}
        if job["container_id"] is not None:
            state["backend_execution_id"] = job["container_id"]
        job.update(phase="deadline_rejected", status=state, result={"status": "unavailable", "usage": [],
                   "issues": ["The fixed wall-time deadline prevented execution from starting."]})
        self.journal.save(submission, job, evidence=evidence, kind="deadline_rejected")
        return state

    def _prepare_dispatch(self, submission, job, operation):
        if "hard_deadline" in job["request"] and self._qualified_hard_clock_basis() != job["request"]["hard_clock"]:
            raise SubmissionConflict("The prepared hard deadline no longer has the same clock basis.")
        rejected = self._deadline_rejection(submission, job, operation)
        if rejected is not None:
            return rejected
        pending = {**job, "phase": operation + "_intent"}
        if operation == "create":
            self.journal.save(submission, pending, evidence=self._creation_intent(submission, job), kind="create_intent")
        else:
            self.journal.save(submission, pending)
        job.update(pending)
        # The journal commit can take long enough to cross the cutoff. Only
        # this holder knows that a freshly persisted intent has not gone out.
        return self._deadline_rejection(submission, job, operation)

    def _creation_intent(self, submission, job):
        """Bounded immutable dispatch authority, committed before any create bytes."""
        value = {"format": "optpilot.docker.create-intent.v1", "backend_id": self.backend_id,
                 "submission_id": submission, "name": job["name"],
                 "request_digest": request_digest(job["request"]),
                 "configuration": self._create_configuration(job["name"], job["request"]),
                 "endpoint": self.journal.endpoint_identity()}
        return decode_json(encode_json(value, max_bytes=MAX_JSON), max_bytes=MAX_JSON)

    def _confirm_created(self, submission, job):
        """Retain recovery as an observation, never manufacture a create response."""
        with self.journal.database() as db:
            intents = list(db.execute("SELECT sequence,value FROM evidence WHERE submission=? AND kind='create_intent'",
                                      (submission,)))
            has_receipt = db.execute("SELECT 1 FROM evidence WHERE submission=? AND kind='create_receipt'",
                                     (submission,)).fetchone() is not None
            inspection = db.execute("SELECT sequence,value FROM evidence WHERE submission=? AND kind='inspection' "
                                    "ORDER BY sequence DESC LIMIT 1", (submission,)).fetchone()
        evidence = None
        if intents:
            if len(intents) != 1:
                raise SubmissionConflict("Creation has ambiguous original dispatch intents.")
            intent = decode_json(intents[0]["value"].encode(), max_bytes=MAX_JSON)
            if intent != self._creation_intent(submission, job):
                raise SubmissionConflict("Original creation intent differs from current authority.")
            if not has_receipt:
                if (inspection is None or inspection["sequence"] <= intents[0]["sequence"]
                        or decode_json(evidence_json("inspection", inspection["value"]).encode(), max_bytes=MAX_JSON)
                        != job["native"]):
                    raise SubmissionConflict("Creation recovery lacks its original inspection.")
                evidence = {"format": "optpilot.docker.create-reconciled.v1",
                            "intent_sequence": intents[0]["sequence"], "intent_digest": request_digest(intent),
                            "inspection_sequence": inspection["sequence"],
                            "inspection_digest": request_digest(job["native"]),
                            "container_id": job["container_id"]}
        # Historical journals without an intent remain usable but gain no
        # fabricated evidence about their past dispatch.
        pending = {**job, "phase": "created"}
        self.journal.save(submission, pending, evidence=evidence, kind="create_reconciled")
        job.update(pending)

    def _dispatch_before_deadline(self, submission, job, arguments):
        operation = arguments[1]
        rejected = self._prepare_dispatch(submission, job, operation)
        if rejected is not None:
            return rejected
        self._recorded_command(submission, job, arguments, operation + "_receipt")
        return None

    def _create_with_engine(self, submission, job):
        rejected = None

        def before_dispatch():
            nonlocal rejected
            rejected = self._prepare_dispatch(submission, job, "create")
            return rejected is None

        try:
            response = self._engine_reader.create_container(
                job["name"], self._create_configuration(job["name"], job["request"]), before_dispatch=before_dispatch,
            )
        except DockerEngineCreateNotDispatched:
            # The request never reached the durable intent gate.
            return self._unknown(submission, job, "Docker connection could not be verified before create dispatch.")
        if rejected is not None:
            return rejected
        status, container_id = response
        if container_id is not None:
            job["container_id"] = container_id
        self.journal.save(submission, job, evidence={
            "transport": "docker_engine", "http_status": status, "container_id": container_id,
        }, kind="create_receipt")
        return None

    def _start_with_engine(self, submission, job):
        if job["cancel_requested"]:
            return self._unknown(submission, job, "Cancellation was requested before start dispatch.")
        rejected = None

        def before_dispatch():
            nonlocal rejected
            rejected = self._prepare_dispatch(submission, job, "start")
            return rejected is None

        try:
            response = self._engine_reader.start_container(job["container_id"], before_dispatch=before_dispatch)
        except DockerEngineStartNotDispatched:
            # The connection did not reach the gate, so the durable created
            # phase permits the same submission to try its original start.
            return self._unknown(submission, job, "Docker connection could not be verified before start dispatch.")
        if rejected is not None:
            return rejected
        self.journal.save(submission, job, evidence={"transport": "docker_engine", "http_status": response,
                          "container_id": job["container_id"]}, kind="start_receipt")
        return None

    def _observe(self, submission, job):
        lookup = job["name"] if job["phase"] == "create_intent" else job["container_id"] or job["name"]
        native = self._inspect(lookup, job["request"])
        if job["container_id"] and job["container_id"] != native["Id"]:
            raise SubmissionConflict("Native execution identity changed.")
        job["container_id"] = native["Id"]
        state = native["State"]
        hard_stop = None
        status = {"created": "accepted", "running": "running", "paused": "running"}.get(state["Status"])
        if state["Status"] == "exited":
            if "hard_deadline" in job["request"]:
                try:
                    hard_stop = terminal_deadline_evidence(native, job["request"]["hard_deadline"])
                except (KeyError, ValueError, TypeError):
                    return self._unknown(submission, job, "Hard deadline terminal evidence is unconfirmed.")
                previous = job["status"]["native"].get("hard_stop")
                if previous is not None and previous != hard_stop:
                    return self._unknown(submission, job, "Native deadline evidence differs from confirmed history.")
            status = "succeeded" if state["ExitCode"] == 0 else "failed"
            if state["ExitCode"] == 130 and job["cancel_requested"] and not state.get("OOMKilled"):
                status = "cancelled"
            if hard_stop is not None and not hard_stop["on_time"]:
                status = "failed"
        old = job["status"]["status"]
        if old in _TERMINAL and status != old:
            return self._unknown(submission, job, "Native terminal state differs from confirmed history.")
        if status is None:
            return self._unknown(submission, job, "Native state cannot yet be mapped.")
        job["native"] = native
        job["status"] = {"backend_execution_id": native["Id"], "status": status,
                         "uncertainty": False, "native": {"state": state, "image_id": native["Image"],
                                                           "created_at": native["Created"]}}
        if hard_stop is not None:
            job["status"]["native"]["hard_stop"] = hard_stop
            job["status"]["native"]["restart_count"] = native["RestartCount"]
        self.journal.save(submission, job, evidence=native)
        if job["phase"] == "start_intent" and status == "accepted":
            return self._unknown(submission, job, "Start may have been sent; automatic restart is forbidden.")
        return job["status"]

    def submit(self, submission_id, request):
        request = self._request(request)
        with self.journal.lock(submission_id):
            name = self._name(submission_id)
            job = self.journal.admit(submission_id, request, {
                "name": name, "phase": "admitted", "container_id": None, "stage": None,
                "status": {"status": "submitted", "uncertainty": True, "native": {"reason": "admitted"}},
                "native": None, "result": None, "cancel_requested": False})
            if job["phase"] == "deadline_rejected":
                return job["status"]
            try:
                if job["phase"] in ("admitted", "staged"):
                    rejected = self._deadline_rejection(submission_id, job, "create")
                    if rejected is not None:
                        return rejected
                self._connect()
                if job["phase"] == "admitted":
                    job["stage"] = stage(self._jobs / name, request, self.resource_store, self.worker,
                                         watchdog=self.watchdog, procedure_worker=self.procedure_worker)
                    job["phase"] = "staged"
                    self.journal.save(submission_id, job)
                if job["phase"] == "staged":
                    if snapshot(self._jobs / name) != job["stage"]:
                        raise SubmissionConflict("Private captured input changed before creation.")
                    if self._engine_lock is None:
                        rejected = self._dispatch_before_deadline(submission_id, job, self._create(name, request))
                    else:
                        rejected = self._create_with_engine(submission_id, job)
                    if rejected is not None:
                        return rejected
                if job["phase"] == "create_intent":
                    # Reconcile by a deterministic name and exact labels. Never
                    # retry an uncertain create or select an unrelated container.
                    status = self._observe(submission_id, job)
                    if status["status"] != "accepted" or status["uncertainty"]:
                        return status
                    self._confirm_created(submission_id, job)
                if job["phase"] == "created":
                    status = self._observe(submission_id, job)
                    if status["status"] != "accepted" or status["uncertainty"]:
                        return status
                    if snapshot(self._jobs / name) != job["stage"]:
                        raise SubmissionConflict("Private captured input changed before start.")
                    if self._engine_lock is None:
                        outcome = self._dispatch_before_deadline(submission_id, job,
                            ["container", "start", job["container_id"]])
                    else:
                        outcome = self._start_with_engine(submission_id, job)
                    if outcome is not None:
                        return outcome
                return self._observe(submission_id, job)
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError):
                # A save may have committed before its caller saw an error.
                # Reload under the same lock so diagnostics cannot roll back
                # a durable intent and thereby authorize a duplicate dispatch.
                durable = self.journal.read(submission_id)
                return self._unknown(submission_id, durable, "Native submission outcome requires reconciliation.")

    def inspect(self, submission_id, backend_execution_id=None):
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown submission identity.")
            if job["phase"] == "deadline_rejected":
                if backend_execution_id is not None and job["container_id"] != backend_execution_id:
                    raise SubmissionConflict("Submission and native execution identities differ.")
                return job["status"]
            if backend_execution_id is not None and job["container_id"] not in (None, backend_execution_id):
                raise SubmissionConflict("Submission and native execution identities differ.")
            try:
                self._connect()
                status = self._observe(submission_id, job)
                if backend_execution_id is not None and job["container_id"] != backend_execution_id:
                    raise SubmissionConflict("Inspected native execution identity differs.")
                if job["phase"] == "start_intent" and status["status"] == "accepted":
                    return self._unknown(submission_id, job, "Start may have been sent; automatic restart is forbidden.")
                return status
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError):
                return self._unknown(submission_id, job, "Original native execution is currently unavailable.")

    def _count_usage(self, job):
        if not self._meter_execution_count:
            return None
        state = (job["native"] or {}).get("State", {})
        started_at = state.get("StartedAt")
        try:
            started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            confirmed_start = started.tzinfo is not None and started.year >= 1970
        except (AttributeError, TypeError, ValueError):
            confirmed_start = False
        if job["phase"] == "deadline_rejected" and not confirmed_start:
            return []
        if job["phase"] != "start_intent" or not confirmed_start or job["container_id"] is None:
            return None
        return [{"cost_id": self.backend_id + ":" + job["container_id"] + ":" + EXECUTION_COUNT_METER,
                 "meter": EXECUTION_COUNT_METER, "amount": 1, "record_ids": []}]

    def budget_usage(self, submission_id, backend_execution_id=None):
        """Read final execution-count usage from the original submission's durable evidence."""
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                return None
            if backend_execution_id is not None and backend_execution_id != job["container_id"]:
                raise SubmissionConflict("Submission and native execution identities differ.")
            if job["status"]["uncertainty"] or job["status"]["status"] not in _TERMINAL:
                return None
            return self._count_usage(job)

    def _usage(self, job):
        counts = self._count_usage(job) or []
        state = (job.get("native") or {}).get("State", {})
        try:
            # Creation is Docker's confirmed acceptance; include waiting before
            # actual start, matching the wall-time meter's acceptance-to-end span.
            start = datetime.fromisoformat(job["native"]["Created"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(state["FinishedAt"].replace("Z", "+00:00"))
            amount = (end - start).total_seconds()
            if start.year < 1970 or amount < 0:
                return counts
        except (KeyError, ValueError, TypeError):
            return counts
        return counts + [{"cost_id": self.backend_id + ":" + job["container_id"] + ":wall_time_seconds",
                          "meter": "wall_time_seconds", "amount": amount, "record_ids": []}]

    def submission_result(self, submission_id):
        """Return a saved result even if no container was needed for rejection."""
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown submission identity.")
            if job["result"] is not None:
                return job["result"]
            backend_execution_id = job["container_id"]
        if backend_execution_id is None:
            return {"status": "pending", "usage": [], "issues": ["Original native execution identity is unconfirmed."]}
        return self.results(backend_execution_id)

    def results(self, backend_execution_id):
        submission = self.journal.find(backend_execution_id)
        result, _ = self._result_with_observation(submission, backend_execution_id)
        return result

    def _result_with_observation(self, submission, backend_execution_id):
        """Pair fresh terminal evidence with complete results under the same lock.

        A saved result can be returned after a reconnect or when its container
        is gone. It carries no fresh native observation in either case.
        """
        with self.journal.lock(submission):
            job = self.journal.read(submission)
            if job is None:
                raise ValueError("Unknown submission identity.")
            if job["container_id"] is None or job["container_id"] != backend_execution_id:
                raise SubmissionConflict("Submission and native execution identities differ.")
            if job["result"] is not None:
                return job["result"], None
            try:
                self._connect()
                status = self._observe(submission, job)
                if status["uncertainty"] or status["status"] not in _TERMINAL:
                    return ({"status": "pending", "usage": self._usage(job),
                             "issues": ["Execution is not confirmed terminal."]}, None)
                output = self._command(["container", "logs", backend_execution_id])
                raw = {"stdout_base64": base64.b64encode(output.stdout).decode(),
                       "stderr_base64": base64.b64encode(output.stderr).decode(), "returncode": output.returncode}
                self.journal.save(submission, job, evidence=raw, kind="raw_output")
                if output.returncode:
                    raise OSError("Native logs unavailable.")
                if status.get("native", {}).get("state", {}).get("ExitCode") == 14:
                    # Consistent with the native alarm. Even flushed bytes may
                    # precede incomplete cleanup and cannot certify success.
                    return ({"status": "incomplete", "usage": self._usage(job),
                             "issues": ["Guardian exited with code 14. Cleanup and result are unconfirmed."]}, None)
                envelope = decode_json(output.stdout, max_bytes=MAX_JSON)
                if type(envelope) is not dict or set(envelope) != {"value", "raw_stdout_base64", "raw_stderr_base64"}:
                    raise ValueError("Guardian result envelope is malformed.")
                value = checked(envelope["value"], RESULT_SCHEMA)
                for name in ("stdout", "stderr"):
                    data = base64.b64decode(envelope["raw_" + name + "_base64"], validate=True)
                    if len(data) > self.config["max_output_bytes"] or value[name + "_bytes"] < len(data):
                        raise ValueError("Guardian byte accounting differs.")
                    truncated = value[name + "_truncated"]
                    if ((not truncated and value[name + "_bytes"] != len(data))
                            or (truncated and (len(data) != self.config["max_output_bytes"]
                                               or value[name + "_bytes"] <= len(data)))):
                        raise ValueError("Guardian truncation accounting differs.")
                    if value["launch_error"] != "invalid_utf8" and data.decode("utf-8") != value[name]:
                        raise ValueError("Guardian output encoding differs.")
                usage = self._usage(job)
                hard_stop = status.get("native", {}).get("hard_stop")
                if hard_stop is not None and not hard_stop["on_time"] and not value["timed_out"]:
                    result = {"status": "incomplete", "usage": usage,
                              "issues": ["Docker confirmed termination after the hard deadline."]}
                elif value["launch_error"] is not None:
                    result = {"status": "incomplete", "value": value, "usage": usage,
                              "issues": ["Program launch or output capture was incomplete."]}
                else:
                    result = {"status": "available", "value": value, "usage": usage, "issues": []}
                job["result"] = result
                self.journal.save(submission, job, evidence=envelope, kind="guardian_result")
                return result, status if result["status"] == "available" else None
            except SubmissionConflict:
                raise
            except (OSError, TimeoutError):
                return ({"status": "pending", "usage": self._usage(job),
                         "issues": ["Original native result acquisition is temporarily unconfirmed."]}, None)
            except (ValueError, KeyError, IndexError, TypeError):
                return ({"status": "incomplete", "usage": self._usage(job),
                         "issues": ["Complete bounded guardian output has not been obtained."]}, None)

    def cancel(self, backend_execution_id):
        submission = self.journal.find(backend_execution_id)
        with self.journal.lock(submission):
            job = self.journal.read(submission)
            if job["phase"] == "deadline_rejected":
                return {"accepted": False, "reason": "Execution is already terminal."}
            try:
                self._connect()
                status = self._observe(submission, job)
                if status["status"] in _TERMINAL and not status["uncertainty"]:
                    return {"accepted": False, "reason": "Execution is already terminal."}
                # The guardian cannot acknowledge SIGTERM while the entire
                # cgroup is frozen. Avoid a three-second grace period that
                # would outlive a hard stop. This is an explicit cancellation,
                # not a clock qualification or a mutation by inspect().
                grace = 3
                deadline = job["request"].get("hard_deadline")
                if status["native"].get("state", {}).get("Paused") or (
                        deadline is not None and time() + grace + HARD_STOP_MARGIN_SECONDS >= deadline):
                    grace = 0
                job["cancel_requested"] = True
                self.journal.save(submission, job, evidence={"container_id": backend_execution_id,
                                  "grace_seconds": grace}, kind="cancel_intent")
                output = self._recorded_command(submission, job,
                                                ["container", "stop", "--time", str(grace), backend_execution_id],
                                                "cancel_receipt")
                return {"accepted": output.returncode == 0,
                        "reason": "Cancellation requested; inspect confirms actual termination."}
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError):
                return {"accepted": False, "reason": "Cancellation outcome is unconfirmed; inspect original execution."}


def main():
    """Actual sequential JSON-line entrypoint for the frozen Backend ProgramRef."""
    backend = None
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_JSON + 2), b""):
        identity = None
        try:
            if len(line) > MAX_JSON + 1 or not line.endswith(b"\n"):
                return 2
            request = decode_json(line, max_bytes=MAX_JSON + 1)
            if type(request) is not dict or set(request) != {"id", "method", "params"}:
                raise ValueError("Invalid backend envelope.")
            identity = request["id"]
            if not isinstance(identity, str) or not identity or len(identity.encode()) > 512:
                return 2
            method, params = request["method"], request["params"]
            if method == "open":
                if type(params) is not dict or set(params) != {"config", "credentials"}:
                    raise ValueError("Invalid open parameters.")
                config = checked(params["config"], RPC_CONFIG_SCHEMA)
                if backend is None:
                    backend = DockerExecutionBackend(**config)
                result = backend.open(**params)
            elif backend is not None and method in {"prepare", "submit", "inspect", "results", "cancel"}:
                if type(params) is not dict:
                    raise ValueError("Invalid method parameters.")
                result = getattr(backend, method)(**params)
            else:
                raise ValueError("Open a supported backend before calling methods.")
            response = {"id": identity, "result": {"outcome": "ok", "value": result}}
        except Exception:
            response = {"id": identity, "result": {"outcome": "unconfirmed", "error": {
                "code": "backend_unconfirmed", "message": "Backend request could not be confirmed."}}}
        sys.stdout.buffer.write(encode_json(response, max_bytes=MAX_JSON) + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
