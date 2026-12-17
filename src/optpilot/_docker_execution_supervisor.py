"""Experimental hot standby for one trusted, gated Docker execution.

The supervisor lives outside the controller and the job's PID namespace.
It authenticates and pins the target *before* spawning its primary guard.
Only the supervisor's own child can be reaped. No discovery, service
installation, public RPC, container creation or production qualification.
"""

import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from ._content_identity import request_digest
from ._docker_execution_host_guard import (
    _cutoff_ns, _handoff, _observe_stop, _verify_target, _watch_bound, _watch_verified,
)
from ._docker_execution_journal import SubmissionConflict
from .sdk.protocol import decode_json, encode_json


_CHILD = """import sys
sys.path.insert(0, sys.argv[1])
from optpilot._docker_execution_supervisor import _guard_main
_guard_main()
"""
_MAX_HANDOFF = 64 * 1024

_STANDBY = """import sys
sys.path.insert(0, sys.argv[1])
from optpilot._docker_execution_supervisor import _standby_main
_standby_main()
"""


def _standby_main():
    from .docker_execution_backend import DockerExecutionBackend

    task = decode_json(sys.stdin.buffer.read(_MAX_HANDOFF + 1), max_bytes=_MAX_HANDOFF)
    backend = DockerExecutionBackend(**task["config"])
    try:
        supervise_one(backend, task["offer"], armed=lambda _: None)
    finally:
        if backend._engine_reader is not None:
            backend._engine_reader.close()


def ensure_supervised(backend, execution):
    """Transfer one guarded job to a controller-independent host standby.

    The inherited file lock avoids duplicate monitors across recovered clients.
    It is never authority to signal a process. The supervisor rechecks the
    original deployment and saved start, and the journal fences release.
    """
    request, state = execution["request"], execution["state"]
    if (not isinstance(request, dict) or request.get("host_guard") != "pid1-usr1.v1"
            or state["status"] != "running" or state["uncertainty"]):
        return
    import fcntl
    from .docker_execution_backend import DockerExecutionBackend

    if type(backend) is not DockerExecutionBackend:
        raise SubmissionConflict("A guarded job needs its original Docker backend.")
    offer = {"submission": execution["submission_id"], "backend_id": execution["backend_id"],
             "container_id": execution["backend_execution_id"], "request_digest": request_digest(request),
             "deadline": request["hard_deadline"]}
    payload = encode_json({"config": backend.config, "offer": offer}, max_bytes=_MAX_HANDOFF)
    root = Path(__file__).resolve().parent.parent
    lock = backend.directory / (request_digest(offer).replace(":", "_") + ".standby")
    descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", _STANDBY, str(root)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(descriptor,),
            close_fds=True, start_new_session=True)
        threading.Thread(target=process.wait, daemon=True).start()
        with process.stdin:
            process.stdin.write(payload)
    finally:
        os.close(descriptor)


def _pin(backend, job):
    native = job["native"]
    return request_digest({
        "deployment": backend.backend_id, "implementation": backend.implementation,
        "endpoint": backend.journal.endpoint_identity(), "request": request_digest(job["request"]),
        "container": native["Id"], "created": native["Created"],
        "started": native["State"]["StartedAt"], "pid": native["State"]["Pid"],
    })


def _mark(marker):
    # Atomic one-byte milestones on a private pipe. A failed write stops the
    # primary before the associated effect. The job never inherits this pipe.
    if os.write(1, marker) != 1:
        raise OSError("Host supervisor could not be notified.")


def _guard_main():
    from .docker_execution_backend import DockerExecutionBackend

    try:
        task = decode_json(sys.stdin.buffer.read(_MAX_HANDOFF + 1), max_bytes=_MAX_HANDOFF)
        backend = DockerExecutionBackend(**task["config"])
        job = _handoff(backend, task["offer"])
        if _pin(backend, job) != task["pin"]:
            raise SubmissionConflict("Primary guard and standby authenticated different executions.")
        _watch_bound(backend, task["offer"], job, armed=lambda _: _mark(b"A"), before_stop=lambda: _mark(b"S"))
    except Exception:
        # A deliberate refusal is never treated as a crash authorizing retry.
        _mark(b"R")
        return
    _mark(b"D")


def _spawn_guard():
    # Use the same frozen package, isolated from cwd and PYTHONPATH. Keep the
    # handoff (including deployment paths) out of the process command line.
    root = Path(__file__).resolve().parent.parent
    return subprocess.Popen([sys.executable, "-I", "-B", "-c", _CHILD, str(root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        close_fds=True, start_new_session=True)


def _run_guard(payload, cutoff_ns):
    # Allow half a second for the primary to stop the sandbox. If stalled,
    # leave the standby the remaining namespace margin. Recheck Unix time
    # periodically instead of granting a fresh relative timeout on recovery.
    with _spawn_guard() as child:
        until = cutoff_ns + 500_000_000
        expired = False
        while True:
            remaining = until - time.time_ns()
            if remaining <= 0:
                expired = True
                child.kill()
                output, _ = child.communicate(timeout=1)
                break
            try:
                output, _ = child.communicate(payload, timeout=min(remaining / 1e9, .2))
                break
            except subprocess.TimeoutExpired:
                payload = None  # communicate resumes the same pipe, never send twice
        return child.returncode, output, expired


def supervise_one(backend, offer, *, armed):
    """Monitor and, if necessary, replace one guard under the original deadline."""
    job = _handoff(backend, offer)
    if job["request"].get("host_guard") != "pid1-usr1.v1":
        raise SubmissionConflict("Automatic takeover requires a gated execution.")
    backend._connect()
    reader = backend._engine_reader
    native = backend._inspect(job["container_id"], job["request"])
    if not _verify_target(native, job):
        raise SubmissionConflict("Cannot arm a standby for a terminal container.")
    pin = _pin(backend, job)
    cutoff_ns = _cutoff_ns(job)
    payload = encode_json({"config": backend.config, "offer": offer, "pin": pin}, max_bytes=_MAX_HANDOFF)
    evidence = {"deadline": job["request"]["hard_deadline"], "cutoff_ns": cutoff_ns,
                "standby_armed_at_ns": time.time_ns(), "takeover": "none"}
    armed(dict(evidence))
    if time.time_ns() >= cutoff_ns:
        return _takeover(reader, job, evidence)
    code, markers, expired = _run_guard(payload, cutoff_ns)
    evidence.update(primary_exit=code, primary_timed_out=expired, primary_observed_at_ns=time.time_ns())
    # The only valid sequence is A (armed, before release), optional S
    # (before the first stop), and D (done) or R (refused). Reject corruption
    # and do not assume that an omitted or truncated receipt means success.
    if markers not in (b"", b"A", b"AS", b"AD", b"ASD", b"R", b"AR", b"ASR"):
        return _observe_stop(reader, job, {**evidence, "takeover": "invalid_evidence"})
    evidence.update(primary_armed=markers.startswith(b"A"), primary_stop_intent=b"S" in markers,
                    primary_refused=markers.endswith(b"R"))
    if b"S" in markers or markers.endswith(b"D"):
        # Even a fatal exit after S is not authority to repeat a stop.
        return _observe_stop(reader, job, evidence)
    if markers == b"R" or (not markers and code == 0):
        return _observe_stop(reader, job, {**evidence, "takeover": "refused"})
    if not markers and not expired and time.time_ns() < cutoff_ns:
        # Before A, release was impossible. Recheck the *same* submission,
        # incarnation and deployment. The durable intent remains final even
        # if the guard died between its commit and publishing A.
        current = _handoff(backend, offer)
        if _pin(backend, current) != pin:
            raise SubmissionConflict("Original guard authority changed during startup.")
        if "host_release_intent" not in current and "host_release_intent" not in job:
            if not _verify_target(backend._inspect(job["container_id"], job["request"]), job):
                return _observe_stop(reader, job, evidence)
            receipt = _watch_bound(backend, offer, current, armed=lambda _: None)
            return {**receipt, **evidence, "takeover": "startup"}
    # A committed or possible release is never repeated. No dependency on
    # the controller lock or its journal after the primary published A.
    return _takeover(reader, job, evidence)


def _takeover(reader, job, evidence):
    receipt = _watch_verified(reader, job, armed=lambda _: None, release_reserved=False)
    return {**receipt, **evidence, "takeover": "stop_only"}
