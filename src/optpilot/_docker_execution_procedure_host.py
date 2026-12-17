"""Experimental isolated Procedure host bound to one native Docker deployment.

The controller keeps the existing durable service journal. PID 1 owns the
private standard streams and can release only after the host guard arms.
Neither the Procedure nor its descendants see the Engine or host database.
"""

from ._content_identity import request_digest
from ._docker_execution_contract import MAX_JSON, checked
from ._docker_execution_host_guard import _verify_target
from ._docker_execution_procedure import MAX_LINE, MAX_RPC
from ._docker_execution_resources import staged_request_bytes
from ._docker_execution_supervisor import ensure_supervised
from ._evaluation_budget_reservations import BudgetAdmissionRejected
from ._evaluation_execution_deadlines import hard_terminal, prepare_guarded, require_window
from ._procedure_contract import input_value, request_value
from ._procedure_store import ProcedureConflict, Store, encode
from .docker_execution_backend import DockerExecutionBackend
from .procedure_runtime import LocalProcedureBackend
from .sdk.protocol import decode_json, encode_json


_PROFILE = "isolated-stdio.v1"


class GuardedProcedureHost:
    """Internal only. Never advertises new launch or platform capabilities."""

    request_state = LocalProcedureBackend.request_state

    def __init__(self, backend):
        if (type(backend) is not DockerExecutionBackend or not backend.config.get("native_engine_reads")
                or not backend.config.get("hard_wall_time") or backend.config.get("meter_execution_count")):
            raise ValueError("An isolated Procedure requires a dedicated native guarded Docker deployment.")
        self.backend, self.backend_id = backend, backend.backend_id
        self.store = Store(backend.directory / "procedure", {"channel": _PROFILE, "backend_id": backend.backend_id,
                                                           "implementation": backend.implementation})

    def binding(self, store):
        return self.backend.binding(store)

    def describe(self):
        return self.backend.describe()

    @staticmethod
    def native_input(value):
        fixed = input_value(value, max_line_bytes=MAX_LINE)
        limits = fixed["start"]["evaluation"]["budget"]["limits"]
        clocks = [limit for limit in limits if limit["meter"] == "wall_time_seconds"]
        if (sum("participant" not in limit for limit in clocks) != 1
                or any(limit["enforcement"] != "hard" for limit in clocks)
                or any(limit["meter"] not in ("wall_time_seconds", "trial_count") for limit in limits)):
            raise ValueError("This Procedure requires a global hard wall-time budget with no unsupported limits.")
        program = fixed["program"]
        return {"source": program["source"], "command": program["command"], "resources": [],
                "stdin": {"start": fixed["start"], "services": fixed["services"]}}

    @staticmethod
    def _original(native):
        value = {**native["stdin"], "program": native["stdin"]["start"]["evaluation"]["procedure"]}
        if encode(GuardedProcedureHost.native_input(value)) != encode(native):
            raise ProcedureConflict("Procedure input differs from the fixed Evaluation.")
        return value

    @staticmethod
    def _deadline(limits):
        if (len(limits) != 1 or limits[0].get("meter") != "wall_time_seconds"
                or limits[0].get("enforcement") != "hard" or set(limits[0]) != {"meter", "enforcement", "deadline"}):
            raise ValueError("The isolated Procedure requires the original global hard wall-time deadline.")
        return limits[0]["deadline"]

    def prepare(self, native, limits):
        self._original(native)
        deadline = self._deadline(limits)
        require_window(deadline)
        baseline = self.backend.prepare(native, [])
        if not baseline["ready"]:
            return baseline
        try:
            guarded = prepare_guarded(self.backend, self.backend.prepare, native, baseline, deadline)
        except BudgetAdmissionRejected as reason:
            return {"ready": False, "issues": [str(reason)], "versions": baseline["versions"], "estimates": {}}
        request = checked({**guarded["request"], "procedure_channel": _PROFILE}, self.describe()["request_schema"])
        staged_request_bytes(request)
        return {**guarded, "request": request}

    def verify(self, request, native, limits):
        if (request.get("backend_id") != self.backend_id or request.get("procedure_channel") != _PROFILE
                or request.get("host_guard") != "pid1-usr1.v1" or "deadline" in request
                or encode(request.get("hard_deadline")) != encode(self._deadline(limits))
                or encode(request["input"]) != encode(native)):
            raise ProcedureConflict("Original Procedure, deployment, guard or absolute deadline differs.")

    def _observe(self, submission, state, *, before_release=None):
        job = self.backend.journal.read(submission)
        execution = {"request": job["request"], "state": state, "submission_id": submission,
                     "backend_execution_id": state.get("backend_execution_id"), "backend_id": self.backend_id}
        if state["status"] in ("succeeded", "failed", "cancelled", "rejected") and not hard_terminal(execution):
            return {**state, "uncertainty": True}
        if before_release is not None and state["status"] == "running" and not state["uncertainty"]:
            before_release(state)
        ensure_supervised(self.backend, execution)
        return state

    def submit(self, submission_id, request):
        return self._observe(submission_id, self.stage(submission_id, request))

    def stage(self, submission_id, request):
        """Start only the waiting PID 1. The runner arms settlement before release."""
        if request.get("procedure_channel") != _PROFILE:
            raise ProcedureConflict("A guarded Procedure cannot submit a regular job.")
        original = self._original(request["input"])
        if submission_id != "procedure:" + original["start"]["program_run_id"]:
            raise ProcedureConflict("The Procedure must keep its original submission identity.")
        self.backend._request(request)
        self.store.admit(submission_id, {"input": original, "native_digest": request_digest(request)})
        return self.backend.submit(submission_id, request)

    def _original_job(self, submission):
        run, job = self.store.read(submission), self.backend.journal.read(submission)
        if job is None or run["request"]["native_digest"] != request_digest(job["request"]):
            raise ProcedureConflict("Original Procedure execution is missing or changed.")
        return run, job

    def inspect(self, submission_id, backend_execution_id=None, *, before_release=None):
        self._original_job(submission_id)
        return self._observe(submission_id, self.backend.inspect(submission_id, backend_execution_id),
                             before_release=before_release)

    def results(self, backend_execution_id):
        self._original_job(self.backend.journal.find(backend_execution_id))
        return self.backend.results(backend_execution_id)

    def submission_result(self, submission_id):
        self._original_job(submission_id)
        return self.backend.submission_result(submission_id)

    def cancel(self, backend_execution_id):
        self._original_job(self.backend.journal.find(backend_execution_id))
        return self.backend.cancel(backend_execution_id)

    def _exchange(self, submission):
        with self.store.lock(submission, kind="channel"):
            run, job = self._original_job(submission)
            if (job["status"]["status"] != "running" or job["status"]["uncertainty"]
                    or "host_release_intent" not in job):
                return
            with self.store.database() as db:
                row = db.execute("""SELECT sequence,frame FROM outbox WHERE submission=? AND state='pending'
                                    ORDER BY sequence LIMIT 1""", (submission,)).fetchone()
            offer = {"after": run["wire_count"], "reply": None if row is None else dict(row)}
            identity = job["container_id"]
            try:
                native = self.backend._inspect(identity, job["request"])
                if not _verify_target(native, job) or native["State"]["Paused"]:
                    return
                output = self.backend._command(["container", "exec", "--interactive", "--user", "0:0", identity,
                    "/usr/local/bin/python3", "-I", "-B", "/optpilot/runtime/_docker_execution_procedure.py"],
                    timeout=3, maximum=MAX_RPC, input=encode_json(offer, max_bytes=MAX_JSON))
            except (OSError, TimeoutError):
                return
            if output.returncode:
                return  # No cursor movement on a lost response or unready socket.
            response = decode_json(output.stdout, max_bytes=MAX_RPC)
            if (set(response) != {"after", "frame", "delivered"} or type(response["after"]) is not int
                    or response["after"] != offer["after"] or type(response["delivered"]) is not int
                    or response["delivered"] < 0 or (row and response["delivered"] > row["sequence"])):
                raise ProcedureConflict("Invalid Procedure service cursor or reply acknowledgement.")
            if row and response["delivered"] == row["sequence"]:
                with self.store.database(write=True) as db:
                    db.execute("UPDATE outbox SET state='sent' WHERE submission=? AND sequence=?",
                               (submission, row["sequence"]))
            if response["frame"] is not None:
                raw = response["frame"].encode()
                value = request_value(decode_json(raw, max_bytes=MAX_LINE - 1), maximum=MAX_LINE)
                # wire_count advances atomically even for an exact request replay.
                self.store.ingest(submission, value, wire_bytes=len(raw) + 1, maximum=MAX_LINE)

    def poll_requests(self, submission_id, *, limit=50):
        self._exchange(submission_id)
        return LocalProcedureBackend.poll_requests(self, submission_id, limit=limit)

    def reply(self, submission_id, reply):
        saved = self.store.reply(submission_id, reply, MAX_LINE)
        self._exchange(submission_id)
        return saved
