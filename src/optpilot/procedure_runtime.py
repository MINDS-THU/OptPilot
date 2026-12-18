"""Persistent, trusted local developer hosting for procedure ProgramRefs.

This same-user POSIX runner is deliberately NOT an isolation boundary. It must
never host untrusted Candidate/FunctionRef code. A detached broker owns the
procedure's pipes; reopening Core only reconnects to its durable journal. A
missing broker without terminal wait evidence is unknown, never a relaunch.
Service permissions and effects belong to Core, not this operational outbox.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

from ._content_identity import request_digest
from ._docker_execution_resources import capture, snapshot
from ._procedure_contract import (
    FORMAT, INPUT_SCHEMA, MAX_JSON, REQUEST_SCHEMA, RESULT_SCHEMA, bounded, closed, copy, input_value, shape,
)
from ._procedure_store import Store, ProcedureConflict, decode, encode
from ._worker_process import run_process
from .definition_resources import freeze_directory
from .sdk.protocol import decode_json, encode_json


CONFIG_SCHEMA = closed({"state_dir": {"type": "string"}, "resource_store": {"type": "string"},
                        "python_executable": {"type": "string"},
                        "max_line_bytes": {"type": "integer", "minimum": 1024, "maximum": 1048576},
                        "max_stderr_bytes": {"type": "integer", "minimum": 256, "maximum": 1048576}})


def _write(path, data, mode=0o444):
    with open(path, "xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        os.fchmod(stream.fileno(), mode)


def _python_identity(executable):
    # Normalize path spelling while preserving a virtualenv's interpreter
    # symlink: following it would make Python discard the venv prefix.
    path = Path(os.path.abspath(Path(executable).expanduser()))
    if not path.is_file() or not os.access(path, os.X_OK) or path.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("Configured Python executable is unavailable or exceeds the identity bound.")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    script = ("import sys,json,platform,importlib.metadata as m; "
              "print(json.dumps({'version':sys.version,'implementation':sys.implementation.name,"
              "'prefix':sys.prefix,'platform':platform.platform(),"
              "'packages':sorted([[d.metadata.get('Name',''),d.version] for d in m.distributions()])}))")
    try:
        # Isolated Python ignores PYTHONDONTWRITEBYTECODE. The interpreter may
        # be inside a signed Desktop bundle, so disable bytecode writes explicitly.
        output = run_process([str(path), "-I", "-B", "-c", script], timeout=10, stdout_limit=1024 * 1024,
                             stderr_limit=4096, env={"PATH": os.defpath})
    except TimeoutError as error:
        raise TimeoutError("The trusted Procedure Python runtime did not return its identity within 10 seconds.") from error
    if output.returncode:
        raise ValueError("Configured Python runtime identity cannot be confirmed.")
    value = decode_json(output.stdout)
    return {"executable": str(path), "sha256": digest, **value}


class LocalProcedureBackend:
    """Backend-compatible trusted procedure host, plus durable request handoff.

    poll_requests/reply never invoke a service. Core must freeze and authorize
    its own (program_run_id,id) journal before effects, then supply ServiceReply.
    A pipe write is not an acknowledgement that the program consumed a reply.
    Stored terminal replies are replayed by original id when explicitly retried.
    """

    def __init__(self, state_dir, *, resource_store, python_executable=sys.executable,
                 max_line_bytes=1024 * 1024, max_stderr_bytes=65536):
        if os.name != "posix":
            raise NotImplementedError("The trusted local procedure host currently requires POSIX.")
        self.directory = Path(state_dir).expanduser().absolute()
        self.resource_store = Path(resource_store).expanduser().absolute()
        executable = Path(os.path.abspath(Path(python_executable).expanduser()))
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("Configured Python executable is unavailable or not executable.")
        self._config = {"state_dir": str(self.directory), "resource_store": str(self.resource_store),
                       "python_executable": str(executable),
                       "max_line_bytes": bounded(max_line_bytes, "max_line_bytes", 1024, 1048576),
                       "max_stderr_bytes": bounded(max_stderr_bytes, "max_stderr_bytes", 256, 1048576)}
        self.python = _python_identity(executable)
        package = Path(__file__).parent
        self._runtime_files = {path.relative_to(package).as_posix(): path.read_bytes()
                               for path in package.rglob("*") if path.is_file()
                               and path.suffix in (".py", ".json", ".sql") and "__pycache__" not in path.parts}
        dependencies = ["procedure_runtime.py", "_procedure_contract.py", "_procedure_store.py", "_procedure_broker.py",
                        "_docker_execution_resources.py", "_content_identity.py", "_database_migrations.py",
                        "_worker_process.py", "definition_resources.py", "definition_validation.py",
                        "schema_validation.py", "sdk/protocol.py"]
        self.implementation = "procedure-host:sha256:" + hashlib.sha256(b"".join(
            name.encode() + b"\0" + self._runtime_files[name] for name in dependencies)).hexdigest()
        self.store = Store(self.directory, {"config": self.config, "python": self.python,
                                             "implementation": self.implementation})
        self.backend_id = self.store.identity
        self._runs = self.directory / "runs"
        self._runs.mkdir(mode=0o700, exist_ok=True)
        if self._runs.is_symlink():
            raise ValueError("Procedure runs need an ordinary private directory.")

    @property
    def config(self):
        return copy(self._config)

    def describe(self):
        return copy({"backend_id": self.backend_id, "config_schema": CONFIG_SCHEMA, "input_schema": INPUT_SCHEMA,
                     "request_schema": REQUEST_SCHEMA, "result_schema": RESULT_SCHEMA, "tools": {},
                     "meters": {"wall_time_seconds": {"unit": "seconds", "enforcement": []}}})

    def open(self, config=None, credentials=None):
        if credentials not in (None, {}):
            raise ValueError("This trusted local host accepts no credentials.")
        if config is not None and copy(config) != self.config:
            raise ProcedureConflict("Fixed procedure host configuration differs.")
        return self.describe()

    def _copy_runtime(self, directory):
        package = directory / "optpilot"
        for name, content in self._runtime_files.items():
            path = package / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, content)

    def binding(self, store):
        with tempfile.TemporaryDirectory(prefix="optpilot-procedure-source-") as directory:
            root = Path(directory)
            self._copy_runtime(root)
            source = freeze_directory(store, root)
        return {"adapter": {"source": source, "command": [self.config["python_executable"], "-m", "optpilot.procedure_runtime"],
                            "options_schema": {"type": "null"}}, "config": copy(self.config), "credentials": {}}

    def _program(self, value):
        value = input_value(value, max_line_bytes=self.config["max_line_bytes"])
        executable = value["program"]["command"][0]
        selected = shutil.which(executable, path=str(Path(self.config["python_executable"]).parent) + os.pathsep + os.defpath)
        selected_path = None if selected is None else Path(selected).resolve()
        configured_path = Path(self.config["python_executable"]).resolve()
        if (selected_path is None or selected_path != configured_path
                or selected_path.parent != configured_path.parent):
            raise ValueError("This host only executes the fixed configured Python interpreter.")
        return value

    def prepare(self, input, limits=None):
        versions = [self.implementation, "python:sha256:" + self.python["sha256"]]
        if limits is not None and (type(limits) is not list or limits):
            return {"ready": False, "issues": ["The trusted developer host cannot enforce AppliedLimit."],
                    "versions": versions, "estimates": {}}
        try:
            value = self._program(input)
            if _python_identity(self.config["python_executable"]) != self.python:
                raise ProcedureConflict("Fixed Python runtime identity changed.")
            capture(self.resource_store, [value["program"]["source"]])
        except Exception:
            return {"ready": False, "issues": ["Procedure, start, service schemas, resources or fixed Python are unsupported."],
                    "versions": versions, "estimates": {}}
        versions.append(value["program"]["source"]["ref"])
        return {"ready": True, "issues": [], "versions": versions, "estimates": {},
                "request": {"format": FORMAT, "backend_id": self.backend_id, "implementation": self.implementation,
                            "python": copy(self.python), "input": value}}

    def _request(self, request):
        request = copy(request)
        shape(request, ("format", "backend_id", "implementation", "python", "input"), "Prepared procedure request")
        if (request["format"] != FORMAT or request["backend_id"] != self.backend_id
                or request["implementation"] != self.implementation or request["python"] != self.python):
            raise ProcedureConflict("Prepared procedure request belongs to a different fixed host/runtime.")
        request["input"] = self._program(request["input"])
        return request

    def _stage(self, submission, request):
        target = self._runs / self.store.coordinate(submission)
        reference = request["input"]["program"]["source"]
        content, manifests = capture(self.resource_store, [reference])
        temporary = Path(tempfile.mkdtemp(prefix=".capture-", dir=self._runs))
        try:
            source = temporary / "source"
            source.mkdir()
            for entry in manifests[reference["ref"]]["entries"]:
                path = source / entry["path"]
                if entry["kind"] == "directory":
                    path.mkdir()
                else:
                    _write(path, content[entry["blob"]], 0o555 if entry["executable"] else 0o444)
            (temporary / "tmp").mkdir(mode=0o700)
            runtime = temporary / "runtime"
            runtime.mkdir()
            self._copy_runtime(runtime)
            tree = snapshot(temporary)
            if target.exists():
                if snapshot(target) != tree:
                    raise ProcedureConflict("Uncommitted staged procedure bytes changed.")
                return tree
            for path in [*temporary.rglob("*"), temporary]:
                if path.is_dir():
                    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
            temporary.rename(target)
            descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return tree
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    def _launch_broker(self, submission, run):
        runtime = self._runs / self.store.coordinate(submission) / "runtime"
        bootstrap = ("import runpy,sys; root=sys.argv.pop(1); sys.path.insert(0,root); "
                     "runpy.run_module('optpilot._procedure_broker',run_name='__main__')")
        command = [self.config["python_executable"], "-I", "-B", "-c", bootstrap, str(runtime), str(self.directory),
                   submission, run["native_id"], request_digest(run["request"])]
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, cwd=runtime, start_new_session=True,
                                   close_fds=True, env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"})
        # Reap our own broker if this controller stays alive. The detached broker
        # remains independent if Core exits; its actual child wait is authoritative.
        threading.Thread(target=process.wait, daemon=True).start()

    def submit(self, submission_id, request):
        request = self._request(request)
        with self.store.lock(submission_id):
            run = self.store.admit(submission_id, request)
            if run["phase"] == "admitted":
                tree = self._stage(submission_id, request)
                self.store.update(submission_id, phase="staged", data={"stage": tree})
                run = self.store.read(submission_id)
            if run["phase"] == "staged":
                if snapshot(self._runs / self.store.coordinate(submission_id)) != run["data"]["stage"]:
                    raise ProcedureConflict("Staged procedure bytes changed before launch.")
                if _python_identity(self.config["python_executable"]) != self.python:
                    raise ProcedureConflict("Fixed Python changed before launch.")
                descriptor = os.open(self.store.lock_file(submission_id, "broker"),
                                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                try:
                    info = os.fstat(descriptor)
                finally:
                    os.close(descriptor)
                with self.store.database(write=True) as db:
                    data = run["data"]
                    data["broker_lock"] = [info.st_dev, info.st_ino]
                    db.execute("UPDATE runs SET phase='broker_intent',data=? WHERE submission=?",
                               (encode(data), submission_id))
                    self.store._enqueue(db, submission_id, request["input"]["start"])
                run = self.store.read(submission_id)
                # This is the only dispatch site. Exceptions or process loss
                # leave broker_intent; subsequent submit never dispatches again.
                try:
                    self._launch_broker(submission_id, run)
                except OSError:
                    with self.store.database(write=True) as db:
                        self.store.evidence(db, submission_id, "broker_launch_unconfirmed", {"native_id": run["native_id"]})
        return self.inspect(submission_id)

    def inspect(self, submission_id, backend_execution_id=None):
        run = self.store.read(submission_id)
        if backend_execution_id is not None and backend_execution_id != run["native_id"]:
            raise ProcedureConflict("Submission and backend execution identities differ.")
        data = run["data"]
        alive = self.store.alive(submission_id, data["broker_lock"])
        uncertainty = run["phase"] != "terminal" and (run["phase"] != "running" or not alive)
        return {"backend_execution_id": run["native_id"], "status": data["status"], "uncertainty": uncertainty,
                "native": {"host": "trusted_local_developer", "phase": run["phase"], "broker_alive": alive,
                           "broker_pid": data["broker_pid"], "child_pid": data["child_pid"],
                           "accepted_at": run["accepted_at"], "started_at": run["started_at"],
                           "ended_at": run["ended_at"], "exit_code": data["exit_code"],
                           "protocol_error": data["protocol_error"]}}

    def _find(self, native):
        with self.store.database() as db:
            row = db.execute("SELECT submission FROM runs WHERE native_id=?", (native,)).fetchone()
        if row is None:
            raise ValueError("Unknown procedure backend execution.")
        return row[0]

    def results(self, backend_execution_id):
        run = self.store.read(self._find(backend_execution_id))
        if run["phase"] != "terminal":
            return {"status": "pending", "usage": [], "issues": ["Actual procedure terminal wait is not confirmed."]}
        data = run["data"]
        value = {"exit_code": data["exit_code"], "stderr": run["stderr"].decode("utf-8", errors="replace"),
                 "stderr_bytes": run["stderr_bytes"], "stderr_truncated": run["stderr_bytes"] > len(run["stderr"]),
                 "protocol_error": data["protocol_error"], "cancelled": data["cancelled"]}
        # Capture keeps raw bytes in SQLite. Decoding replacement may expand;
        # bound the author-facing diagnostic string independently of byte count.
        rendered = value["stderr"].encode()
        value["stderr_truncated"] = value["stderr_truncated"] or len(rendered) > self.config["max_stderr_bytes"]
        value["stderr"] = rendered[-self.config["max_stderr_bytes"]:].decode(errors="ignore")
        amount = run["ended_at"] - run["accepted_at"]
        known = math.isfinite(amount) and amount >= 0
        usage = [{"cost_id": run["native_id"] + ":wall_time_seconds", "meter": "wall_time_seconds",
                  "amount": amount, "record_ids": []}] if known else []
        return {"status": "available", "value": value, "usage": usage,
                "issues": [] if known else ["Host wall clock does not confirm a nonnegative elapsed duration."]}

    def cancel(self, backend_execution_id):
        submission = self._find(backend_execution_id)
        run = self.store.read(submission)
        if run["phase"] == "terminal":
            return {"accepted": False, "reason": "Procedure is already terminal."}
        if not self.store.alive(submission, run["data"]["broker_lock"]):
            return {"accepted": False, "reason": "Original broker is unavailable; child termination remains unknown."}
        self.store.update(submission, data={"cancel_requested": True})
        return {"accepted": True, "reason": "Cancellation queued; inspect confirms actual procedure termination."}

    def poll_requests(self, submission_id, *, limit=50):
        bounded(limit, "limit", 1, 500)
        self.store.read(submission_id)
        result, size = [], 0
        with self.store.database() as db:
            rows = db.execute("SELECT * FROM requests WHERE submission=? AND terminal=0 ORDER BY sequence LIMIT ?",
                              (submission_id, limit))
            for row in rows:
                size += len(row["request"].encode()) + len((row["reply"] or "").encode()) + 256
                if size > MAX_JSON:
                    break
                reply = decode(row["reply"]) if row["reply"] is not None else None
                result.append({"sequence": row["sequence"], "request": decode(row["request"]),
                               "reply": None if reply is None else {key: value for key, value in reply.items() if key != "id"}})
        return result

    def reply(self, submission_id, reply):
        return self.store.reply(submission_id, reply, self.config["max_line_bytes"])

    def request_state(self, submission_id, request_id):
        self.store.read(submission_id)
        with self.store.database() as db:
            row = db.execute("SELECT * FROM requests WHERE submission=? AND request_id=?", (submission_id, request_id)).fetchone()
            if row is None:
                raise ValueError("Unknown procedure service request.")
            deliveries = {entry[0]: entry[1] for entry in db.execute(
                "SELECT state,COUNT(*) FROM outbox WHERE submission=? AND request_id=? GROUP BY state",
                (submission_id, request_id))}
        return {"sequence": row["sequence"], "request": decode(row["request"]),
                "reply": decode(row["reply"]) if row["reply"] is not None else None,
                "terminal": bool(row["terminal"]), "delivery_counts": deliveries}

    def workspace(self, submission_id):
        self.store.read(submission_id)
        return self._runs / self.store.coordinate(submission_id) / "source"


def main():
    backend = None
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_JSON + 1), b""):
        if len(line) > MAX_JSON or not line.endswith(b"\n"):
            return 2
        try:
            message = decode_json(line, max_bytes=MAX_JSON)
            shape(message, ("id", "method", "params"), "Backend envelope")
            from ._procedure_contract import text
            identity = text(message["id"], "Backend request id")
        except Exception:
            return 2
        try:
            method, params = message["method"], message["params"]
            if method == "open":
                shape(params, ("config", "credentials"), "Backend open")
                if backend is None:
                    backend = LocalProcedureBackend(**params["config"])
                value = backend.open(**params)
            elif backend is not None and method in {"prepare", "submit", "inspect", "results", "cancel", "poll_requests", "reply", "request_state"}:
                value = getattr(backend, method)(**params)
            else:
                raise ValueError("Open the procedure host before using its supported methods.")
            result = {"outcome": "ok", "value": value}
        except Exception:
            from .sdk.protocol import error_result
            result = error_result("unconfirmed", "procedure_host_unconfirmed", "The original request requires reconciliation.")
        sys.stdout.buffer.write(encode_json({"id": identity, **result}, max_bytes=MAX_JSON) + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
