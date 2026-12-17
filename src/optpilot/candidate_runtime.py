"""Isolated persistent Candidate duplex runtime backed by a local Docker engine.

The immutable guardian owns the real Candidate pipes and private spool. Core
controller loss only loses an RPC client; it does not restart the Candidate.
The container remains an evidence service after the child and all its sandbox
descendants exit. Runtime caps are not AppliedLimit enforcement promises.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
from datetime import datetime
import math
import os
from pathlib import Path
import re
import shutil
import sys
from threading import Lock

from jsonschema import ValidationError

from ._candidate_artifact_capture import MAX_BYTES, MAX_ENTRIES, artifact_path, decode_snapshot
from ._backend_source import freeze_backend_source
from ._candidate_channel_store import ChannelStore, candidate_replay_id
from ._candidate_contract import (CAPS_SCHEMA, CONFIG_SCHEMA, COUNT_CONFIG_SCHEMA, COUNT_NATIVE_CONFIG_SCHEMA,
    COUNT_REQUEST_SCHEMA, FORMAT, INPUT_SCHEMA, NATIVE_CONFIG_SCHEMA, REQUEST_SCHEMA, RESULT_SCHEMA)
from ._candidate_resources import freeze_candidate_sdk, freeze_generator_sdk, stage_candidate
from ._content_identity import BlobRef, canonical_json_bytes, request_digest
from ._docker_execution_contract import EXECUTION_COUNT_METER, checked, execution_limits
from ._docker_execution_journal import Journal, SubmissionConflict
from ._docker_execution_resources import capture, snapshot
from ._experiment_store import database, transaction
from ._native_docker_engine import NativeDockerEngine
from ._worker_process import run_process
from .definition_resources import DIRECTORY_FORMAT, store_directory, store_file
from .docker_execution_backend import DockerExecutionBackend, _connect_docker_cli, _local_docker_endpoint, _validate_docker_image
from .sdk.candidate_protocol import decode_json, encode_json, program_wire, validate_program_transport
from .sdk.protocol import _validator


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_RPC_MAX = 4 * 1024 * 1024
_TMPFS = {"/work": "rw,nosuid,nodev,noexec,size=16777216,mode=700,uid=65532,gid=65532",
          "/control": "rw,nosuid,nodev,noexec,size=134217728,mode=700,uid=0,gid=0"}
_GENERATOR_ARTIFACT_TMPFS = {"/artifacts": "rw,nosuid,nodev,noexec,size=33554432,mode=711,uid=0,gid=0"}
_ENGINE_TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d{1,9})?(Z|[+-]\d{2}:\d{2})", re.ASCII)


def _canonical_candidate_backend_binding(binding):
    """Canonicalize only the live Python executable path in a Candidate binding."""
    if not isinstance(binding, dict):
        return None
    result = deepcopy(binding)
    try:
        command = result["adapter"]["command"]
        if not isinstance(command, list) or not command or not isinstance(command[0], str):
            return None
        executable = command[0]
        selected = executable if Path(executable).is_absolute() else shutil.which(executable)
        if selected is None:
            return None
        resolved = Path(selected).resolve(strict=True)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return None
        command[0] = str(resolved)
        return result
    except (KeyError, OSError, TypeError, ValueError):
        return None


def _candidate_backend_binding_matches(observed, expected):
    """Require byte equality except for symlink spellings of the executable."""
    observed = _canonical_candidate_backend_binding(observed)
    expected = _canonical_candidate_backend_binding(expected)
    return observed is not None and expected is not None and observed == expected


class GuardianRequestUnconfirmed(ValueError):
    """The original guardian did not confirm the attempted request."""


class CandidateDockerBackend:
    """Provider-private native authority; no Core actor or permission inference.

    deliver_input must be called only after Core rechecks current delivery
    authority. No host reconnect automatically replays previously eligible
    inputs. poll_output commits provider receipts before returning envelopes;
    Core remains responsible for its own durable program-message journal.
    max_messages and max_journal_bytes bound the guardian's combined admitted
    channel. Provider recovery separately bounds outbound/replay intents and
    acquired inbound frames by those same caps, for at most twice the logical
    frame budget; these are not physical SQLite file-size limits.
    """

    _json_command = DockerExecutionBackend._json_command

    def __init__(self, state_dir, *, resource_store, image_id, docker_command="docker", timeout_seconds=3600,
                 max_line_bytes=1048576, max_stderr_bytes=65536, max_messages=100000, max_journal_bytes=67108864,
                 native_engine_reads=False, meter_execution_count=False):
        if os.name != "posix":
            raise NotImplementedError("Candidate Docker runtime currently requires POSIX.")
        if type(native_engine_reads) is not bool:
            raise ValueError("Candidate native_engine_reads must be a boolean.")
        if type(meter_execution_count) is not bool:
            raise ValueError("Candidate meter_execution_count must be a boolean.")
        self.directory = Path(state_dir).expanduser().absolute()
        self.resource_store = Path(resource_store).expanduser().absolute()
        self.executable = shutil.which(docker_command) or str(Path(docker_command).expanduser().absolute())
        config = {"state_dir": str(self.directory), "resource_store": str(self.resource_store),
            "image_id": image_id, "docker_command": self.executable, "timeout_seconds": timeout_seconds,
            "max_line_bytes": max_line_bytes, "max_stderr_bytes": max_stderr_bytes, "max_messages": max_messages,
            "max_journal_bytes": max_journal_bytes}
        self._meter_execution_count = meter_execution_count
        self._request_schema = COUNT_REQUEST_SCHEMA if meter_execution_count else REQUEST_SCHEMA
        if meter_execution_count:
            self._config_schema = COUNT_NATIVE_CONFIG_SCHEMA if native_engine_reads else COUNT_CONFIG_SCHEMA
            config["meter_execution_count"] = True
        else:
            self._config_schema = NATIVE_CONFIG_SCHEMA if native_engine_reads else CONFIG_SCHEMA
        if native_engine_reads:
            config["native_engine_reads"] = True
        self.config = checked(config, self._config_schema)
        if any(value in str(self.directory) for value in (",", "\r", "\n")):
            raise ValueError("Candidate staging path cannot contain commas or newlines.")
        self.caps = {key: self.config[key] for key in CAPS_SCHEMA["properties"]}
        root = Path(__file__).parent
        paths = sorted(root.glob("_candidate_*.py")) + [Path(__file__), root / "sdk/candidate.py", root / "sdk/candidate_protocol.py"]
        paths.append(root / "_docker_execution_watchdog.py")
        self.implementation = "candidate-runtime:sha256:" + hashlib.sha256(
            b"".join(path.name.encode() + b"\0" + path.read_bytes() for path in paths)).hexdigest()
        self.runtime_files = {"guardian.py": (root / "_candidate_guardian.py").read_bytes(),
                              "client.py": (root / "_candidate_rpc_client.py").read_bytes(),
                              "_docker_execution_watchdog.py": (root / "_docker_execution_watchdog.py").read_bytes(),
                              "_candidate_artifact_capture.py": (root / "_candidate_artifact_capture.py").read_bytes(),
                              "candidate_protocol.py": (root / "sdk/candidate_protocol.py").read_bytes()}
        self.journal = Journal(self.directory, {"format": FORMAT, "config": self.config, "implementation": self.implementation})
        self.backend_id = self.journal.identity
        self.channel = ChannelStore(self.journal, self.caps)
        self._endpoint = None
        self._engine_lock = Lock() if native_engine_reads else None
        self._engine_reader = None
        self._jobs = self.directory / "jobs"
        self._jobs.mkdir(mode=0o700, exist_ok=True)
        if self._jobs.is_symlink():
            raise ValueError("Candidate capture directory cannot be a symlink.")

    def _command(self, arguments, *, endpoint=True, timeout=10, maximum=_RPC_MAX, input=b"",
                 _pinned_endpoint=None, _before_dispatch=None):
        environment = {"PATH": os.defpath, "HOME": str(Path.home())}
        if os.environ.get("DOCKER_CONFIG"):
            environment["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
        command = [self.executable]
        if endpoint:
            if _pinned_endpoint is None and self._endpoint is None:
                self._connect()
            selected = _pinned_endpoint if _pinned_endpoint is not None else self._endpoint
            if self._engine_lock is not None and len(arguments) >= 2 and arguments[0] == "container" and arguments[1] != "inspect":
                self._verify_cli_effect(selected)
            command += ["--host", selected]
        if _before_dispatch is not None:
            _before_dispatch()
        return run_process(command + list(arguments), input=input, timeout=timeout, env=environment,
                           stdout_limit=maximum, stderr_limit=65536)

    def _cli_daemon(self, endpoint):
        info = self._json_command(["info", "--format", '{"id":{{json .ID}},"os":{{json .OSType}}}'],
                                  _pinned_endpoint=endpoint)
        if not isinstance(info, dict) or info.get("os") != "linux" or not isinstance(info.get("id"), str) or not info["id"]:
            raise ValueError("The local Linux Docker daemon identity could not be confirmed.")
        return info["id"]

    def _verify_cli_effect(self, endpoint):
        authority = self.journal.endpoint_identity()
        reader = self._engine_reader
        if reader is None or authority is None or authority["endpoint"] != endpoint:
            raise SubmissionConflict("Candidate CLI effect requires its original Docker endpoint.")
        daemon_id = authority["daemon_id"]
        if self._cli_daemon(endpoint) != daemon_id or reader.identity().daemon_id != daemon_id:
            raise SubmissionConflict("Candidate Docker daemon changed before the CLI effect.")

    def _connect(self):
        if self._engine_lock is None:
            return _connect_docker_cli(self)
        with self._engine_lock:
            authority = self.journal.endpoint_identity()
            endpoint = _local_docker_endpoint(self)
            if authority is not None and authority["endpoint"] != endpoint:
                raise SubmissionConflict("The original Candidate Docker endpoint has changed.")
            if self._engine_reader is not None:
                if authority is None or self._engine_reader.identity().daemon_id != authority["daemon_id"]:
                    raise SubmissionConflict("The original Candidate Docker daemon has changed.")
                return _validate_docker_image(self._engine_reader.inspect_image(self.config["image_id"]), self.config["image_id"])
            daemon_id = self._cli_daemon(endpoint) if authority is None else authority["daemon_id"]
            reader = NativeDockerEngine(endpoint, expected_daemon_id=daemon_id, max_json_bytes=_RPC_MAX)
            try:
                image_id = self.config["image_id"]
                image = _validate_docker_image(reader.inspect_image(image_id), image_id)
                self.journal.endpoint({"endpoint": endpoint, "daemon_id": daemon_id})
            except BaseException:
                reader.close()
                raise
            self._engine_reader = reader
            return image

    def _dispatch_lifecycle(self, command, submission, job, phase):
        def persist_intent():
            job["phase"] = phase
            self.journal.save(submission, job)

        if self._engine_lock is None:
            persist_intent()
            return self._command(command)
        # A failed fresh authority check here precedes the durable intent. Once
        # the intent exists, recovery must inspect the original container.
        return self._command(command, _before_dispatch=persist_intent)

    def describe(self):
        meters = {"wall_time_seconds": {"unit": "seconds", "enforcement": []}}
        if self._meter_execution_count:
            meters[EXECUTION_COUNT_METER] = {"unit": "executions", "enforcement": ["admission", "hard"]}
        return {"backend_id": self.backend_id, "config_schema": self._config_schema, "input_schema": INPUT_SCHEMA,
                "request_schema": self._request_schema, "result_schema": RESULT_SCHEMA, "tools": {}, "meters": meters}

    def open(self, config=None, credentials=None):
        if credentials not in (None, {}):
            raise ValueError("Candidate local backend accepts no credentials.")
        if config is not None and checked(config, self._config_schema) != self.config:
            raise SubmissionConflict("Candidate deployment configuration differs.")
        return self.describe()

    def binding(self, store):
        source = freeze_backend_source(store, Path(__file__).parent, include_file_symlinks=False)
        binding = {"adapter": {"source": source, "command": [sys.executable, "-m", "optpilot.candidate_runtime"],
                                "options_schema": {"type": "null"}}, "config": dict(self.config), "credentials": {}}
        canonical = _canonical_candidate_backend_binding(binding)
        if canonical is None:
            raise ValueError("The Candidate runtime interpreter is not a resolvable executable.")
        return canonical

    def _startup(self, value, *, prepared=False):
        wire = program_wire(value["start"])
        start = validate_program_transport(value["start"], direction="outbound", wire=wire,
                                           max_bytes=self.caps["max_line_bytes"])
        if (start["sequence"] != 1 or start["payload"].get("type") != "program_started"
                or not value["program"]["command"][0] or len(encode_json(start)) + 1 > self.caps["max_line_bytes"]):
            raise ValueError("Invalid fixed program startup.")
        _validator(value["program"]["options_schema"]).validate(start["payload"]["options"])
        if wire == "generator" and value["resources"]:
            raise ValueError("The isolated Generator launch has no fixed resource grants beyond its source and SDK.")
        expected_sdk = freeze_generator_sdk(self.resource_store) if wire == "generator" else freeze_candidate_sdk(self.resource_store)
        if value["sdk"] != expected_sdk:
            if prepared:
                raise SubmissionConflict("Prepared program SDK dependency differs.")
            raise ValueError("The native SDK dependency must contain the fixed minimal SDK bytes.")

    def prepare(self, input, limits=None):
        versions = [self.implementation]
        if not self._meter_execution_count and limits is not None and (type(limits) is not list or limits):
            return {"ready": False, "issues": ["AppliedLimit enforcement is unsupported."], "estimates": {}, "versions": versions}
        try:
            admission, hard, count_limits = execution_limits(limits, meter_execution_count=self._meter_execution_count)
            if admission is not None or hard is not None:
                raise ValueError("Candidate wall-time deadline enforcement is unsupported.")
        except ValueError as error:
            return {"ready": False, "issues": [str(error)], "estimates": {}, "versions": versions}
        try:
            value = checked(input, INPUT_SCHEMA)
            self._startup(value)
            self._connect()
            references = [value["program"]["source"], value["sdk"], *value["resources"]]
            capture(self.resource_store, references)
            versions.extend([self.config["image_id"], *(item["ref"] for item in references)])
            request = {"format": FORMAT, "backend_id": self.backend_id, "image_id": self.config["image_id"],
                       "implementation": self.implementation, "input": value, "caps": self.caps}
            if count_limits:
                request["execution_count_limits"] = count_limits
            estimates = {EXECUTION_COUNT_METER: 1} if self._meter_execution_count else {}
            return {"ready": True, "issues": [], "request": checked(request, self._request_schema), "estimates": estimates, "versions": list(dict.fromkeys(versions))}
        except (OSError, ValueError, TypeError, KeyError, IndexError, TimeoutError, ValidationError):
            return {"ready": False, "issues": ["Candidate fixed input, SDK, local image or isolation requirements are unavailable."],
                    "estimates": {}, "versions": versions}

    def _request(self, request):
        request = checked(request, self._request_schema)
        if any(request[key] != expected for key, expected in {"backend_id": self.backend_id, "image_id": self.config["image_id"],
                "implementation": self.implementation, "caps": self.caps}.items()):
            raise SubmissionConflict("Prepared Candidate request belongs to a different deployment.")
        self._startup(request["input"], prepared=True)
        return request

    def _name(self, submission):
        return "optpilot-candidate-" + hashlib.sha256((self.backend_id + "\0" + submission).encode()).hexdigest()

    @staticmethod
    def _tmpfs(job):
        if program_wire(job["request"]["input"]["start"]) == "generator":
            return {**_TMPFS, **_GENERATOR_ARTIFACT_TMPFS}
        return _TMPFS

    def _create(self, job):
        command = ["container", "create", "--name", job["name"], "--pull", "never", "--restart", "no",
            "--label", "optpilot.candidate=" + self.backend_id, "--label", "optpilot.request=" + request_digest(job["request"]),
            "--read-only", "--network", "none", "--cap-drop", "ALL", "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "KILL",
            "--security-opt", "no-new-privileges", "--user", "0:0", "--pids-limit", "64", "--memory", "268435456", "--cpus", "1",
            "--ipc", "private", "--workdir", "/optpilot/runtime", "--no-healthcheck", "--log-driver", "none",
            "--entrypoint", "/usr/local/bin/python3"]
        for path, options in self._tmpfs(job).items():
            command += ["--tmpfs", path + ":" + options]
        for leaf in ("source", "sdk", "runtime", "resources"):
            command += ["--mount", "type=bind,src=" + str(self._jobs / job["name"] / leaf) + ",dst=/optpilot/" + leaf + ",readonly,bind-recursive=disabled"]
        return command + [job["request"]["image_id"], "-I", "-B", "/optpilot/runtime/guardian.py"]

    def _inspect_container(self, job):
        identity = job["container_id"] or job["name"]
        if self._engine_lock is None:
            native = self._json_command(["container", "inspect", identity])[0]
        else:
            if self._engine_reader is None:
                self._connect()
            native = self._engine_reader.inspect_container(identity)
        config, host = native["Config"], native["HostConfig"]
        labels = config.get("Labels") or {}
        if (labels.get("optpilot.candidate") != self.backend_id or labels.get("optpilot.request") != request_digest(job["request"])
            or native.get("Image") != self.config["image_id"] or (job["container_id"] and job["container_id"] != native["Id"])):
            raise SubmissionConflict("Candidate native ownership changed.")
        if (config.get("User") != "0:0" or not host.get("ReadonlyRootfs") or host.get("NetworkMode") != "none"
            or set(host.get("CapDrop") or []) != {"ALL"}
            or {item.removeprefix("CAP_") for item in host.get("CapAdd") or []} != {"SETUID", "SETGID", "KILL"}
            or set(host.get("SecurityOpt") or []) != {"no-new-privileges"} or host.get("Privileged") or host.get("PidMode")
            or host.get("AutoRemove") or host.get("Memory") != 268435456 or host.get("NanoCpus") != 1000000000
            or host.get("PidsLimit") != 64 or host.get("IpcMode") != "private" or host.get("Tmpfs") != self._tmpfs(job)
            or host.get("Devices") or host.get("DeviceRequests") or host.get("Binds")
            or host.get("RestartPolicy", {}).get("Name") != "no" or host.get("LogConfig", {}).get("Type") != "none"):
            raise SubmissionConflict("Candidate isolation profile changed.")
        expected = {"/optpilot/" + leaf: str(self._jobs / job["name"] / leaf) for leaf in ("source", "sdk", "runtime", "resources")}
        mounts = native.get("Mounts", [])
        if len(mounts) != 4 or any(item.get("Type") != "bind" or item.get("RW") or expected.get(item["Destination"]) != item["Source"] for item in mounts):
            raise SubmissionConflict("Candidate explicit mounts changed.")
        declared = host.get("Mounts") or []
        if len(declared) != 4 or any(item.get("BindOptions") != {"NonRecursive": True} for item in declared):
            raise SubmissionConflict("Candidate grants cannot include recursive host mounts.")
        if (config.get("Entrypoint") != ["/usr/local/bin/python3"] or config.get("Cmd") != ["-I", "-B", "/optpilot/runtime/guardian.py"]
            or config.get("WorkingDir") != "/optpilot/runtime" or config.get("Tty") or config.get("Healthcheck") != {"Test": ["NONE"]}):
            raise SubmissionConflict("Candidate guardian command changed.")
        started = native["State"].get("StartedAt")
        if self._meter_execution_count:
            if type(native.get("RestartCount")) is not int or native["RestartCount"] != 0:
                raise SubmissionConflict("Counted Candidate requires a container with no restarts.")
            native_status = native["State"]["Status"]
            if native_status == "created" and self._valid_started_at(started):
                raise SubmissionConflict("Counted Candidate was already started.")
            if native_status == "running":
                if job["phase"] != "start_intent":
                    raise SubmissionConflict("Counted Candidate start lacks its original start intent.")
                if not self._valid_started_at(started):
                    raise ValueError("Counted Candidate start is unconfirmed.")
        if job.get("engine_started_at") and started != job["engine_started_at"]:
            raise SubmissionConflict("Original Candidate guardian was restarted; it cannot be adopted.")
        if native["State"]["Status"] == "running":
            job["engine_started_at"] = started
        job["container_id"] = native["Id"]
        return native

    @staticmethod
    def _valid_started_at(value):
        match = _ENGINE_TIMESTAMP.fullmatch(value) if type(value) is str else None
        if match is None:
            return False
        # Docker uses RFC3339Nano. Older Python accepts fewer fractional digits;
        # verify the whole-second date here and retain the original bytes.
        try:
            started = datetime.fromisoformat(match[1] + match[2].replace("Z", "+00:00"))
            return started.year >= 1970
        except ValueError:
            return False

    def _inspect_original(self, submission, job):
        # All provider callers hold the original submission lock. Retain the
        # first verified start before the independent guardian RPC can fail.
        previous_start = job.get("engine_started_at")
        native = self._inspect_container(job)
        if self._meter_execution_count and job.get("engine_started_at") and not previous_start:
            self.journal.save(submission, job, evidence={"container_id": job["container_id"],
                "started_at": job["engine_started_at"], "restart_count": 0}, kind="native_start")
        return native

    def _count_usage(self, job):
        if not self._meter_execution_count:
            return None
        started = job.get("engine_started_at")
        identity = job.get("container_id")
        if job["phase"] == "cancelled_before_create" and started is None and identity is None:
            return []
        if job["phase"] != "start_intent" or not self._valid_started_at(started) or not identity:
            return None
        return [{"cost_id": self.backend_id + ":" + identity + ":" + EXECUTION_COUNT_METER,
                 "meter": EXECUTION_COUNT_METER, "amount": 1, "record_ids": []}]

    def budget_usage(self, submission_id, backend_execution_id=None):
        """Acquire the final count from durable original start and terminal evidence."""
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                return None
            if backend_execution_id is not None and backend_execution_id != job["container_id"]:
                raise SubmissionConflict("Candidate native identity differs.")
            if job["status"]["uncertainty"] or job["status"]["status"] not in _TERMINAL:
                return None
            return self._count_usage(job)

    def _rpc(self, job, method, params=None):
        output = self._command(["container", "exec", "--interactive", "--user", "0:0", job["container_id"],
            "/usr/local/bin/python3", "-I", "-B", "/optpilot/runtime/client.py"],
            input=encode_json({"method": method, "params": params}, max_bytes=_RPC_MAX), maximum=_RPC_MAX, timeout=10)
        if output.returncode:
            raise OSError("Original Candidate guardian RPC is unavailable.")
        response = decode_json(output.stdout, max_bytes=_RPC_MAX)
        if type(response) is not dict or response.get("ok") is not True or set(response) != {"ok", "value"}:
            raise GuardianRequestUnconfirmed("Candidate guardian could not confirm the request.")
        return response["value"]

    def _unknown(self, submission, job, reason):
        self.journal.save(submission, job, evidence={"reason": reason}, kind="unconfirmed")
        return {**job["status"], **({"backend_execution_id": job["container_id"]} if job["container_id"] else {}),
                "uncertainty": True, "native": {"reason": reason}}

    def _observe(self, submission, job, native=None):
        if job["phase"] == "cancelled_before_create":
            return job["status"]
        if native is None:
            native = self._inspect_original(submission, job)
        if native["State"]["Status"] == "created":
            job["status"] = {"backend_execution_id": native["Id"], "status": "accepted", "uncertainty": False, "native": {"guardian": "created"}}
            self.journal.save(submission, job)
            if job["phase"] == "start_intent":
                return self._unknown(submission, job, "Original start may have been dispatched; restart is forbidden.")
            return job["status"]
        if native["State"]["Status"] != "running":
            return self._unknown(submission, job, "Guardian is absent or stopped; original Candidate effects require reconciliation.")
        return self._record_observation(submission, job, native, self._rpc(job, "inspect"))

    def _record_observation(self, submission, job, native, state):
        if type(state) is not dict or state.get("status") not in {"accepted", "running", *_TERMINAL} or type(state.get("uncertainty")) is not bool:
            raise ValueError("Malformed guardian state.")
        if state["status"] in _TERMINAL and (state.get("ended_at") is None or state.get("sandbox_empty") is not True):
            raise ValueError("Guardian terminal claim lacks actual wait/descendant cleanup.")
        terminal = state["status"] in _TERMINAL and not state["uncertainty"]
        count = self._count_usage(job) if terminal else []
        if terminal and self._meter_execution_count:
            if count is None:
                raise ValueError("Counted Candidate terminal observation lacks a confirmed original start.")
            if state.get("result") is None:
                raise ValueError("Counted Candidate terminal observation lacks a confirmed guardian result.")
        previous = job["status"]
        if previous["status"] in _TERMINAL and state["status"] != previous["status"]:
            raise SubmissionConflict("Confirmed Candidate terminal state changed.")
        if state.get("result") is not None:
            try:
                value = checked(state["result"], RESULT_SCHEMA)
            except ValidationError as error:
                if not self._meter_execution_count:
                    raise
                raise ValueError("Malformed counted Candidate result.") from error
            usage, issues = list(count or []), []
            try:
                start = datetime.fromisoformat(native["Created"].replace("Z", "+00:00")).timestamp()
            except (KeyError, TypeError, ValueError):
                start = None
            end = state.get("ended_at")
            if end is not None:
                if type(start) in (int, float) and type(end) in (int, float) and math.isfinite(start) and math.isfinite(end) and end >= start:
                    usage.append({"cost_id": "candidate:" + request_digest({"backend": self.backend_id, "submission": submission}),
                                  "meter": "wall_time_seconds", "amount": end - start, "record_ids": []})
                else:
                    issues.append("Actual Candidate use duration is unavailable.")
            result = {"status": "available" if terminal else "incomplete",
                      "value": value, "usage": usage, "issues": issues}
            if job["result"] is not None and job["result"]["status"] == "available" and job["result"] != result:
                raise SubmissionConflict("Confirmed Candidate result changed.")
            job["result"] = result
        job["status"] = {"backend_execution_id": native["Id"], "status": state["status"], "uncertainty": state["uncertainty"],
                         "native": {"guardian": state, "image_id": self.config["image_id"]}}
        self.journal.save(submission, job, evidence=state, kind="guardian_observation")
        return job["status"]

    def _inspect_and_poll(self, submission, request, backend_execution_id, *, after_sequence, limit):
        """Observe a confirmed original running submission and one bounded channel page.

        None means the fast path is inapplicable. A missing page in an observed
        result means the caller must still perform its normal channel acquisition.
        State and each inbound frame keep their existing independent durable writes.
        """
        self.channel.outputs(submission, after_sequence, limit)
        request = self._request(request)
        with self.journal.lock(submission):
            job = self.journal.read(submission)
            if job is None:
                return None
            if canonical_json_bytes(job["request"]) != canonical_json_bytes(request):
                raise SubmissionConflict("Candidate prepared request differs from the original.")
            if job["container_id"] != backend_execution_id:
                raise SubmissionConflict("Candidate native identity differs.")
            if (not backend_execution_id or not job.get("engine_started_at") or job["phase"] != "start_intent"
                or job["status"]["status"] != "running" or job["status"]["uncertainty"] is not False
                or job.get("cancel_requested") or program_wire(request["input"]["start"]) != "candidate"):
                return None
            try:
                self._connect()
                native = self._inspect_original(submission, job)
                if native["State"]["Status"] != "running":
                    return self._observe(submission, job, native), None
                last = self.channel.last_output(submission)
                response = self._rpc(job, "inspect_poll", {"after_sequence": last, "limit": limit})
                if type(response) is not dict or set(response) != {"state", "page"}:
                    raise ValueError("Malformed combined Candidate observation.")
                state, page = response["state"], response["page"]
                status = self._record_observation(submission, job, native, state)
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError, TypeError):
                return self._unknown(submission, job, "Original Candidate guardian is unavailable; no replacement was launched."), None
            if status["status"] != "running" or status["uncertainty"]:
                if page is not None:
                    raise ValueError("Non-running Candidate observation cannot include a live page.")
                return status, None
            if type(page) is not list or len(page) > limit:
                raise ValueError("Malformed combined Candidate output page.")
            for value in page:
                if type(value) is not dict or type(value.get("sequence")) is not int or value["sequence"] != last + 1:
                    raise ValueError("Candidate output history does not extend its saved sequence.")
                self.channel.save(submission, "inbound", value, wire="candidate")
                last += 1
            return status, self.channel.outputs(submission, after_sequence, limit)

    def submit(self, submission_id, request):
        request = self._request(request)
        with self.journal.lock(submission_id):
            job = self.journal.admit(submission_id, request, {"name": self._name(submission_id), "phase": "admitted",
                "container_id": None, "stage": None, "engine_started_at": None, "result": None,
                "status": {"status": "submitted", "uncertainty": True, "native": {"reason": "admitted"}}})
            start = request["input"]["start"]
            self.channel.save(submission_id, "outbound", start, wire=program_wire(start))
            if job["phase"] == "cancelled_before_create":
                return job["status"]
            if job.get("cancel_requested"):
                return self._cancel_existing(submission_id, job)
            try:
                self._connect()
                if job["phase"] == "admitted":
                    job["stage"] = stage_candidate(self._jobs / job["name"], request, self.resource_store, self.runtime_files)
                    job["phase"] = "staged"
                    self.journal.save(submission_id, job)
                if job["phase"] == "staged":
                    if snapshot(self._jobs / job["name"]) != job["stage"]:
                        raise SubmissionConflict("Candidate capture changed before create.")
                    output = self._dispatch_lifecycle(self._create(job), submission_id, job, "create_intent")
                    self.journal.save(submission_id, job, evidence={"returncode": output.returncode}, kind="create_receipt")
                if job["phase"] == "create_intent":
                    native = self._inspect_original(submission_id, job)
                    if native["State"]["Status"] != "created":
                        return self._unknown(submission_id, job, "Unexpected native state before first start.")
                    job["phase"] = "created"
                    self.journal.save(submission_id, job)
                if job["phase"] == "created":
                    native = self._inspect_original(submission_id, job)
                    if native["State"]["Status"] != "created" or snapshot(self._jobs / job["name"]) != job["stage"]:
                        raise SubmissionConflict("Candidate capture or native identity changed before start.")
                    output = self._dispatch_lifecycle(["container", "start", job["container_id"]],
                                                      submission_id, job, "start_intent")
                    self.journal.save(submission_id, job, evidence={"returncode": output.returncode}, kind="start_receipt")
                return self._observe(submission_id, job)
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError, TypeError):
                return self._unknown(submission_id, job, "Original Candidate submission is unconfirmed; it was not replaced.")

    def inspect(self, submission_id, backend_execution_id=None):
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown Candidate submission.")
            if backend_execution_id is not None and job["container_id"] != backend_execution_id:
                raise SubmissionConflict("Candidate native identity differs.")
            if job["phase"] == "cancelled_before_create":
                return job["status"]
            try:
                self._connect()
                return self._observe(submission_id, job)
            except SubmissionConflict:
                raise
            except (OSError, ValueError, TimeoutError, KeyError, IndexError, TypeError):
                return self._unknown(submission_id, job, "Original Candidate guardian is unavailable; no replacement was launched.")

    def results(self, backend_execution_id):
        submission = self.journal.find(backend_execution_id)
        return self.submission_result(submission)

    def submission_result(self, submission_id):
        """Private acquisition also covers a confirmed no-process cancellation."""
        self.inspect(submission_id)
        job = self.journal.read(submission_id)
        return job["result"] or {"status": "pending", "usage": [], "issues": ["Original Candidate result has not been acquired."]}

    def _observed_result(self, submission_id, state):
        """Read the result paired with this exact observation, or require a fresh one.

        Native observation saves status (including guardian evidence) and result
        together. Recheck that pair under the original submission lock; a stale
        or unconfirmed response must use submission_result after releasing it.
        This reads durable evidence, without caching or claiming live state.
        """
        if not isinstance(state, dict) or state.get("uncertainty") is not False:
            return None
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None or canonical_json_bytes(job["status"]) != canonical_json_bytes(state):
                return None
            return job["result"] or {"status": "pending", "usage": [], "issues": ["Original Candidate result has not been acquired."]}

    def _cancel_existing(self, submission_id, job):
        # A create/start intent is never absence evidence. Observe/cancel the
        # original only; in particular a created container is never started here.
        try:
            self._connect()
            state = self._observe(submission_id, job)
            if state["status"] in _TERMINAL and not state["uncertainty"]:
                return state
            native = self._inspect_original(submission_id, job)
            if native["State"]["Status"] == "running":
                receipt = self._rpc(job, "cancel")
                if type(receipt) is not dict or set(receipt) != {"accepted"} or type(receipt["accepted"]) is not bool:
                    raise ValueError("Malformed Candidate cancel acknowledgement.")
                self.journal.save(submission_id, job, evidence=receipt, kind="cancel_receipt")
                return self._observe(submission_id, job)
        except SubmissionConflict:
            raise
        except (OSError, ValueError, TimeoutError, KeyError, IndexError, TypeError):
            pass
        return self._unknown(submission_id, job, "Original cancellation is unconfirmed; no new process was started.")

    def cancel_submission(self, submission_id, request):
        """Cancel an exact prepared submission, including before first dispatch.

        The durable provider lock proves absence only before any create intent.
        A tombstone prevents all later submits from starting this identity.
        Existing ambiguous effects remain subject to original native recovery.
        """
        request = self._request(request)
        with self.journal.lock(submission_id):
            job = self.journal.admit(submission_id, request, {"name": self._name(submission_id), "phase": "admitted",
                "container_id": None, "stage": None, "engine_started_at": None, "result": None,
                "status": {"status": "submitted", "uncertainty": True, "native": {"reason": "admitted"}}})
            if job["phase"] == "cancelled_before_create":
                return job["status"]
            job["cancel_requested"] = True
            if job["phase"] in ("admitted", "staged"):
                job["phase"] = "cancelled_before_create"
                job["status"] = {"status": "cancelled", "uncertainty": False,
                                 "native": {"reason": "cancelled_before_create", "native_effects": "not_dispatched"}}
                job["result"] = {"status": "available", "value": {"exit_code": None, "stderr": "", "stderr_bytes": 0,
                    "stderr_truncated": False, "protocol_error": None, "cancelled": True}, "usage": [], "issues": []}
                self.journal.save(submission_id, job, evidence=job["status"], kind="cancelled_before_create")
                return job["status"]
            self.journal.save(submission_id, job, evidence={"requested": True}, kind="cancel_intent")
            return self._cancel_existing(submission_id, job)

    def deliver_input(self, submission_id, envelope):
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown original Candidate submission.")
            if (type(envelope) is dict and type(envelope.get("payload")) is dict
                and envelope["payload"].get("type") == "program_started" and envelope != job["request"]["input"]["start"]):
                raise SubmissionConflict("Candidate program startup is immutable.")
            wire = program_wire(job["request"]["input"]["start"])
            value = self.channel.save(submission_id, "outbound", envelope, wire=wire)
            confirmed = self.channel.sent_receipt(submission_id, value, wire=wire)
            if confirmed is not None:
                return confirmed
            self._connect()
            self._inspect_original(submission_id, job)
            receipt = self._rpc(job, "deliver", value)
            if (type(receipt) is not dict or set(receipt) != {"message_id", "sequence", "phase"}
                or receipt["message_id"] != value["message_id"] or type(receipt["sequence"]) is not int or receipt["sequence"] != value["sequence"]
                or receipt["phase"] not in ("queued", "sending", "sent")):
                raise ValueError("Malformed Candidate delivery receipt.")
            self.channel.save(submission_id, "outbound", value, receipt, wire=wire)
            return receipt

    def poll_output(self, submission_id, *, after_sequence=0, limit=100):
        # Validate bounds even if native acquisition fails or no messages exist.
        self.channel.outputs(submission_id, after_sequence, limit)
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown original Candidate submission.")
            if job["phase"] == "cancelled_before_create":
                return self.channel.outputs(submission_id, after_sequence, limit)
            self._connect()
            self._inspect_original(submission_id, job)
            values = self._rpc(job, "poll", {"after_sequence": self.channel.last_output(submission_id), "limit": limit})
            if type(values) is not list or len(values) > limit:
                raise ValueError("Malformed Candidate output page.")
            wire = program_wire(job["request"]["input"]["start"]) if values else None
            for value in values:
                self.channel.save(submission_id, "inbound", value, wire=wire)
            return self.channel.outputs(submission_id, after_sequence, limit)

    def save_generator_artifact(self, submission_id, *, request_id, journal_id, path):
        """Freeze a path requested through the original Generator channel."""
        if (any(type(item) is not str for item in (request_id, journal_id, path))
                or not journal_id or len(journal_id.encode("utf-8")) > 512):
            raise ValueError("Invalid Generator capture identity.")
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None or program_wire(job["request"]["input"]["start"]) != "generator":
                raise ValueError("Artifact requires the original Generator submission.")
            saved = self.channel.generator_artifact(submission_id, request_id, journal_id, "save_artifact", {"path": path})
            if saved is not None:
                return saved
            self._connect()
            self._inspect_original(submission_id, job)
            response = self._rpc(job, "save_artifact", {"request_id": request_id, "journal_id": journal_id, "path": path})
            if type(response) is not dict:
                raise ValueError("Malformed Generator capture response.")
            if set(response) == {"error"} and response["error"] in ("artifact_unavailable", "artifact_limit"):
                receipt = response
            elif set(response) == {"snapshot"}:
                receipt = {"ref": self._store_workspace_snapshot(response["snapshot"])}
            else:
                raise ValueError("Malformed Generator capture response.")
            return self.channel.generator_artifact(submission_id, request_id, journal_id, "save_artifact", {"path": path}, receipt=receipt)

    def read_generator_artifact(self, submission_id, *, request_id, journal_id, ref):
        """Map verified immutable content into the original Generator sandbox."""
        destination = str(artifact_path(ref))
        if (type(request_id) is not str or type(journal_id) is not str
                or not journal_id or len(journal_id.encode("utf-8")) > 512):
            raise ValueError("Invalid Generator artifact identity.")
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None or program_wire(job["request"]["input"]["start"]) != "generator":
                raise ValueError("Artifact requires the original Generator submission.")
            self.channel.generator_artifact(submission_id, request_id, journal_id, "read_artifact", {"ref": ref})
            try:
                snapshot = self._read_workspace_snapshot(ref)
                params = {"request_id": request_id, "journal_id": journal_id, "ref": ref, "snapshot": snapshot}
                encode_json(params, max_bytes=_RPC_MAX - 128)
            except ValueError:
                return {"error": "artifact_unavailable"}
            self._connect()
            self._inspect_original(submission_id, job)
            receipt = self._rpc(job, "read_artifact", params)
            if (receipt == {"path": destination} or receipt == {"error": "artifact_limit"}
                    or receipt == {"error": "artifact_unavailable"}):
                return receipt
            raise ValueError("Malformed Generator artifact mapping receipt.")

    def _read_workspace_snapshot(self, reference):
        content, manifests = capture(self.resource_store, [reference], max_bytes=MAX_BYTES * 2, max_entries=MAX_ENTRIES)
        ref = reference["ref"]
        if reference["class"] == "File":
            snapshot = {"kind": "file", "data": base64.b64encode(content[ref]).decode("ascii")}
        else:
            entries = []
            remaining = MAX_BYTES
            for entry in manifests[ref]["entries"]:
                entry = dict(entry)
                if entry["kind"] == "file":
                    data = content[entry.pop("blob")]
                    remaining -= len(data)
                    if remaining < 0:
                        raise ValueError("Artifact mapping exceeds the content limit.")
                    entry["data"] = base64.b64encode(data).decode("ascii")
                entries.append(entry)
            snapshot = {"kind": "directory", "entries": entries}
        decode_snapshot(snapshot)
        return snapshot

    def _store_workspace_snapshot(self, snapshot):
        captured = decode_snapshot(snapshot)
        with database(self.resource_store) as db, transaction(db):
            if type(captured) is bytes:
                return store_file(db, captured)
            content, entries = {}, []
            for entry in captured:
                if entry["kind"] == "file":
                    data = entry.pop("data")
                    blob = str(BlobRef.from_bytes(data))
                    if blob in content and content[blob] != data:
                        raise ValueError("Different captured bytes share a content identity.")
                    content[blob] = data
                    entry = {**entry, "blob": blob}
                entries.append(entry)
            return store_directory(db, {"format": DIRECTORY_FORMAT, "entries": entries}, content)

    def replay_input(self, submission_id, envelope, *, replay_id):
        """Queue one explicitly authorized replay; retries reconcile that attempt.

        This private identity never changes the public message ID or sequence.
        A normal delivery receipt cannot confirm this separate pipe write.
        """
        with self.journal.lock(submission_id):
            job = self.journal.read(submission_id)
            if job is None:
                raise ValueError("Unknown original Candidate submission.")
            if (type(envelope) is dict and type(envelope.get("payload")) is dict
                and envelope["payload"].get("type") == "program_started" and envelope != job["request"]["input"]["start"]):
                raise SubmissionConflict("Candidate program startup is immutable.")
            wire = program_wire(job["request"]["input"]["start"])
            value = self.channel.save_replay(submission_id, replay_id, envelope, wire=wire)
            confirmed = self.channel.sent_receipt(submission_id, value, replay_id=replay_id, wire=wire)
            if confirmed is not None:
                return confirmed
            self._connect()
            self._inspect_original(submission_id, job)
            receipt = self._rpc(job, "replay", {"replay_id": replay_id, "envelope": value})
            if type(receipt) is not dict:
                raise ValueError("Malformed private replay receipt.")
            # Validate and persist the attempt-specific receipt before exposing
            # it. A lost RPC reply leaves the exact original attempt retryable.
            self.channel.save_replay(submission_id, replay_id, value, receipt, wire=wire)
            return receipt

    def cancel(self, backend_execution_id):
        submission = self.journal.find(backend_execution_id)
        with self.journal.lock(submission):
            job = self.journal.read(submission)
            self.journal.save(submission, job, evidence={"requested": True}, kind="cancel_intent")
            self._connect()
            self._inspect_original(submission, job)
            result = self._rpc(job, "cancel")
            if type(result) is not dict or set(result) != {"accepted"} or type(result["accepted"]) is not bool:
                raise ValueError("Malformed Candidate cancel acknowledgement.")
            return {"accepted": result["accepted"], "reason": "Guardian cleanup requested; inspect confirms actual termination."}


def main():
    backend = None
    while True:
        line = sys.stdin.buffer.readline(_RPC_MAX + 1)
        if not line:
            break
        if len(line) > _RPC_MAX:
            return 2
        identity = None
        try:
            request = decode_json(line, max_bytes=_RPC_MAX)
            if type(request) is not dict or set(request) != {"id", "method", "params"}:
                return 2
            identity = request["id"]
            if type(identity) is not str or not identity or len(identity.encode()) > 512:
                return 2
            method, params = request["method"], request["params"]
            if method == "open" and type(params) is dict and set(params) == {"config", "credentials"}:
                if backend is None:
                    backend = CandidateDockerBackend(**checked(params["config"], COUNT_NATIVE_CONFIG_SCHEMA))
                result = backend.open(**params)
            elif backend is not None and method in {"prepare", "submit", "inspect", "results", "cancel", "budget_usage", "deliver_input", "replay_input", "poll_output", "save_generator_artifact", "read_generator_artifact"} and type(params) is dict:
                result = getattr(backend, method)(**params)
            else:
                raise ValueError("Unsupported Candidate backend method.")
            reply = {"id": identity, "result": {"outcome": "ok", "value": result}}
        except Exception:
            reply = {"id": identity, "result": {"outcome": "unconfirmed", "error": {
                "code": "candidate_unconfirmed", "message": "Original Candidate request requires reconciliation.", "details": None}}}
        sys.stdout.buffer.write(encode_json(reply, max_bytes=_RPC_MAX) + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["CandidateDockerBackend", "candidate_replay_id", "freeze_candidate_sdk", "freeze_generator_sdk"]
