"""Experimental host-side stop of one already identified Docker execution.

No public RPC, job discovery, name lookup, creation, restart or Docker socket
mount. The trusted host process receives one immutable handoff from a test
controller. After arming it needs neither the controller nor its journal lock.
It is not a production hard-limit qualification or an Evaluation supervisor.
"""

from decimal import Decimal
import os
import re
import time

from ._content_identity import request_digest
from ._docker_execution_clock import HARD_STOP_MARGIN_SECONDS, terminal_deadline_evidence
from ._docker_execution_contract import hard_deadline_value
from ._docker_execution_journal import SubmissionConflict
from ._native_docker_engine import (
    DockerEngineReleaseNotDispatched, DockerEngineReleaseUnconfirmed,
    DockerEngineStopNotDispatched, DockerEngineStopUnconfirmed, DockerEngineUnavailable,
)


def _handoff(backend, offer):
    """Verify the persisted start before accepting the single-use authority."""
    container = offer["container_id"]
    if not isinstance(container, str) or not re.fullmatch("[a-f0-9]{64}", container):
        raise ValueError("Host deadline guard needs a full immutable container ID.")
    if (not backend.config.get("native_engine_reads") or not backend.config.get("hard_wall_time")
            or offer["backend_id"] != backend.backend_id):
        raise SubmissionConflict("Host deadline guard requires the exact native deployment.")
    submission = offer["submission"]
    job = backend.journal.read(submission)
    if (not job or job["phase"] != "start_intent" or job["container_id"] != container
            or job["name"] != backend._name(submission) or job["status"]["status"] != "running"
            or job["status"]["uncertainty"] or job["status"]["backend_execution_id"] != container):
        raise SubmissionConflict("The original submission has no confirmed running container.")
    request = job["request"]
    if (request.get("backend_id") != backend.backend_id or request.get("implementation") != backend.implementation
            or request_digest(request) != offer["request_digest"]
            or hard_deadline_value(offer["deadline"]) != hard_deadline_value(request.get("hard_deadline"))):
        raise SubmissionConflict("The handoff request or its original deadline differs.")
    return job


def _verify_target(native, job):
    """Check ownership, original incarnation and complete isolation profile."""
    original = job["native"]
    labels = native["Config"]["Labels"]
    state = native["State"]
    # The Engine emits effective mounts from a map. Compare the complete
    # records keyed by distinct destinations, never their enumeration order.
    def mounts(record):
        entries = record["Mounts"]
        indexed = {item.get("Destination"): item for item in entries}
        if None in indexed or len(indexed) != len(entries):
            raise SubmissionConflict("Host deadline stop refused: incomplete or duplicate mount destinations.")
        return indexed

    if mounts(native) != mounts(original):
        raise SubmissionConflict("Host deadline stop refused: effective mounts changed.")
    for key in ("Id", "Created", "Config", "HostConfig"):
        if native[key] != original[key]:
            raise SubmissionConflict(f"Host deadline stop refused: {key} changed.")
    if (native["Id"] != job["container_id"] or native["Name"] != "/" + job["name"]
            or native["Image"] != job["request"]["image_id"]
            or labels.get("optpilot.backend") != job["request"]["backend_id"]
            or labels.get("optpilot.request") != request_digest(job["request"])
            or state["StartedAt"] != original["State"]["StartedAt"]
            or native["HostConfig"]["RestartPolicy"]["Name"] != "no"
            or type(native["RestartCount"]) is not int or native["RestartCount"] != 0):
        raise SubmissionConflict("Host deadline stop refused: container identity or ownership differs.")
    if state["Status"] == "exited":
        return False
    if (state["Status"] not in ("running", "paused") or state["Running"] is not True
            or state["Paused"] is not (state["Status"] == "paused") or state["Restarting"] is not False
            or state["Dead"] is not False or type(state["Pid"]) is not int or state["Pid"] <= 0
            or state["Pid"] != original["State"]["Pid"]):
        raise SubmissionConflict("Host deadline stop refused: process identity or state is uncertain.")
    return True


def _reserve_release(backend, offer, job, cutoff_ns):
    """Give at most one process the right to send a signal to the waiting PID 1.

    A crash after committing intent can forfeit this run. It can never turn
    a missing receipt into permission to signal a second time.
    """
    if "host_guard" not in job["request"]:
        return False  # stop-only observation of an existing execution
    if job["request"]["host_guard"] != "pid1-usr1.v1":
        raise SubmissionConflict("Unknown PID 1 gate.")
    expected = {**offer, "started_at": job["native"]["State"]["StartedAt"]}
    if "host_release_intent" in job:
        if job["host_release_intent"] != expected:
            raise SubmissionConflict("Saved host release does not match the original authority.")
        return False
    while time.time_ns() < cutoff_ns:
        logs = backend._command(["container", "logs", job["container_id"]], timeout=1)
        if logs.returncode or logs.stdout:
            return False
        if logs.stderr == b"optpilot.waiting-for-host.v1\n":
            break
        if logs.stderr:
            return False
        time.sleep(.025)
    else:
        return False
    with backend.journal.lock(offer["submission"]):
        latest = _handoff(backend, offer)
        if "host_release_intent" in latest or latest["cancel_requested"] or time.time_ns() >= cutoff_ns:
            return False
        if latest["native"]["State"]["StartedAt"] != expected["started_at"]:
            raise SubmissionConflict("Container startup changed before host release.")
        latest["host_release_intent"] = expected
        backend.journal.save(offer["submission"], latest, evidence=expected, kind="host_release_intent")
        return True


def _cutoff_ns(job):
    deadline = Decimal(str(job["request"]["hard_deadline"]))
    return int((deadline - Decimal(str(HARD_STOP_MARGIN_SECONDS))) * 1_000_000_000)


def watch_one(backend, offer, *, armed, before_stop=None):
    """Run in a separate host process. All times use the original Unix clock."""
    job = _handoff(backend, offer)
    return _watch_bound(backend, offer, job, armed=armed, before_stop=before_stop)


def _watch_bound(backend, offer, job, *, armed, before_stop=None):
    """Use the exact authenticated snapshot. Never silently switch incarnations."""
    backend._connect()
    native = backend._inspect(job["container_id"], job["request"])
    if not _verify_target(native, job):
        raise SubmissionConflict("Cannot arm a new host stop for a terminal container.")
    release_reserved = _reserve_release(backend, offer, job, _cutoff_ns(job))
    return _watch_verified(backend._engine_reader, job, armed=armed, release_reserved=release_reserved,
                           before_stop=before_stop)


def _watch_verified(reader, job, *, armed, release_reserved=False, before_stop=None):
    # No journal, lock, or controller access after this point. No new relative
    # runtime is granted when the controller delays handoff or the host wakes.
    deadline = job["request"]["hard_deadline"]
    cutoff_ns = _cutoff_ns(job)
    container = job["container_id"]
    evidence = {"deadline": deadline, "armed_at_ns": time.time_ns(), "guard_pid": os.getpid(),
                "cutoff_ns": cutoff_ns, "stop_requested_at_ns": None, "stop_http_status": None,
                "release_reserved": release_reserved, "release_requested_at_ns": None,
                "release_http_status": None, "stop_pre_dispatch_retries": 0}
    armed(dict(evidence))

    def authorize_release(current):
        if not _verify_target(current, job) or current["State"]["Paused"]:
            return False
        now = time.time_ns()
        if not evidence["armed_at_ns"] <= now < cutoff_ns:
            return False
        evidence["release_requested_at_ns"] = now
        return True

    if release_reserved:
        try:
            evidence["release_http_status"] = reader._release_verified(container, authorize=authorize_release)
        except (DockerEngineReleaseNotDispatched, DockerEngineReleaseUnconfirmed, DockerEngineUnavailable):
            # Keep the armed stop even if the release may not have arrived.
            evidence["release_unconfirmed"] = True

    def authorize(current):
        if not _verify_target(current, job):
            return False
        now = time.time_ns()
        if now < cutoff_ns:
            raise SubmissionConflict("Clock moved backwards before the host stop.")
        if before_stop is not None and evidence["stop_requested_at_ns"] is None:
            before_stop()
        evidence.update(stop_requested_at_ns=now, paused=current["State"]["Paused"])
        return True

    # A supervised primary may end early on authenticated terminal evidence.
    # Its independent standby still owns the fixed cutoff if this read stalls.
    # Keep standalone and takeover guards free of any extra blocking reads.
    next_check = time.monotonic() + .2
    while (remaining := cutoff_ns - time.time_ns()) > 0:
        if before_stop is not None and remaining > 10_000_000_000 and time.monotonic() >= next_check:
            observed = _observe_stop(reader, job, evidence)
            if observed["terminal"]:
                return observed
            next_check = time.monotonic() + .5
            continue
        time.sleep(min(remaining / 1e9, .1))
    for attempt in range(3):
        try:
            evidence["stop_http_status"] = reader._stop_verified(container, authorize=authorize)
            break
        except DockerEngineStopUnconfirmed:
            # Never repeat a possibly delivered stop. A fresh inspection is
            # the only way to report termination, even after a successful POST.
            evidence["response_unconfirmed"] = True
            break
        except (DockerEngineStopNotDispatched, DockerEngineUnavailable):
            # The guarded POST was never attempted. A new connection must
            # authenticate the daemon and check the same container again.
            if attempt == 2:
                evidence["stop_not_dispatched"] = True
                break
            evidence["stop_pre_dispatch_retries"] += 1
            time.sleep(.025)
    return _observe_stop(reader, job, evidence)


def _observe_stop(reader, job, evidence):
    """Only original daemon evidence may confirm a stop, even after guard loss."""
    try:
        current = reader.inspect_container(job["container_id"])
    except DockerEngineUnavailable:
        return {**evidence, "terminal": False}
    if _verify_target(current, job):
        return {**evidence, "terminal": False}
    return {**evidence, "terminal": True, "stop": terminal_deadline_evidence(current, job["request"]["hard_deadline"]),
            "exit_code": current["State"]["ExitCode"], "pid": current["State"]["Pid"]}
