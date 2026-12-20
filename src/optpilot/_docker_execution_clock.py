"""Read-only proof that a direct native Docker daemon shares Core's wall clock.

A Unix socket alone is insufficient: Docker Desktop and socket proxies can
forward to another machine/VM. A native Linux dockerd peer in the same kernel
time namespace supplies necessary clock evidence, not hard-limit qualification.
No probe container is launched by prepare.
"""

from __future__ import annotations

import calendar
from datetime import datetime
from decimal import Decimal
import os
from pathlib import Path
import re
import select
import socket
import stat
import struct
import sys

from ._docker_execution_watchdog import HARD_STOP_MARGIN_SECONDS as HARD_STOP_MARGIN_SECONDS

# Exact Python/glibc guardian runtime exercised by the native mechanism tests.
# Other images need the same watchdog/isolation qualification before admission.
HARD_WALL_TIME_IMAGES = {
    "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337": "aarch64",
}

_DOCKERD = {Path(directory) / "dockerd" for directory in (
    "/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin",
)}


def _check_daemon_identity(root, uid):
    """Require an operator-installed binary, not just a task named dockerd."""
    executable = (root / "exe").resolve(strict=True)
    if uid != 0 or executable not in _DOCKERD:
        raise ValueError("Hard wall-time requires a direct, system-installed dockerd executable.")
    for path in (executable, *executable.parents):
        metadata = path.lstat()
        if (metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                or not (stat.S_ISREG if path == executable else stat.S_ISDIR)(metadata.st_mode)):
            raise ValueError("The dockerd executable and all parent directories must be root-controlled.")
    if not os.path.samestat(executable.stat(), (root / "exe").stat()):
        raise ValueError("Running dockerd does not match the installed executable.")


def _peer_clock(channel, root, uid):
    # Acquire the handle from this socket, never from a numeric PID that
    # could have been reused. Missing kernel/Python support is a refusal.
    pidfd = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERPIDFD)
    try:
        monitor = select.poll()
        monitor.register(pidfd, select.POLLIN)
        _check_daemon_identity(root, uid)
        namespace = Path("/proc/self/ns/time").stat().st_ino
        if (root / "ns/time").stat().st_ino != namespace:
            raise ValueError("Core and Docker do not share the same kernel time namespace.")
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if (root / "root/proc/sys/kernel/random/boot_id").read_text().strip() != boot_id:
            raise ValueError("Core and Docker do not share the same kernel boot identity.")
        if not boot_id or namespace < 1 or monitor.poll(0):
            raise OSError("Incomplete or expired clock proof.")
        return {"kind": "linux-kernel-realtime.v1", "boot_id": boot_id, "time_namespace": namespace}
    finally:
        os.close(pidfd)


def native_clock_basis(endpoint):
    if sys.platform != "linux":
        raise ValueError("Hard wall-time requires a native Linux Docker daemon; VM clock synchronization is unverified.")
    if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
        raise ValueError("Hard wall-time requires a direct local Docker Unix socket; remote clocks are unsupported.")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(1)
            channel.connect(endpoint[7:])
            peer, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            root = Path("/proc") / str(peer)
            if (root / "comm").read_text().strip() != "dockerd":
                raise ValueError("Hard wall-time requires a direct dockerd peer; a socket proxy cannot prove the clock basis.")
            return _peer_clock(channel, root, uid)
    except (OSError, AttributeError, struct.error) as error:
        raise ValueError("Hard wall-time clock proof is unavailable; direct dockerd peer, SO_PEERPIDFD and /proc access are required.") from error


def _utc_nanoseconds(value):
    # Docker emits up to nine fractional digits. datetime.timestamp() would
    # truncate to microseconds and could certify a late stop as on time.
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)", value)
    if not match:
        raise ValueError("A UTC timestamp from Docker is required.")
    seconds = calendar.timegm(datetime.fromisoformat(match[1]).timetuple())
    if seconds < 0:
        raise ValueError("Missing Docker timestamp.")
    return seconds * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))


def terminal_deadline_evidence(native, deadline):
    """Bind a hard request to its native stop. Never infer a stop from logs."""
    state = native["State"]
    if (state["Status"] != "exited" or any(state[key] is not False for key in (
            "Running", "Paused", "Restarting", "Dead"))
            or type(state["Pid"]) is not int or state["Pid"] != 0
            or type(native["RestartCount"]) is not int or native["RestartCount"] != 0
            or type(state["ExitCode"]) is not int):
        raise ValueError("Docker did not confirm final termination without restart.")
    created, started, finished = map(_utc_nanoseconds, (native["Created"], state["StartedAt"], state["FinishedAt"]))
    if not created <= started <= finished:
        raise ValueError("Docker terminal timestamps are inconsistent.")
    # The request is a JSON number. Compare against its decimal representation.
    return {"deadline": deadline, "finished_at": state["FinishedAt"],
            "on_time": finished <= Decimal(str(deadline)) * 1_000_000_000}
