"""Standalone, isolated root guardian. Only its child executes granted source.

Run with Python -I and an absolute path in a read-only runtime mount. This file
uses only the standard library. Docker gives the guardian SETUID/SETGID/KILL;
the child drops identity and every usable capability before its first exec.
The child never receives the guardian's stdout, state directory or daemon FD.
"""

import base64
import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time


sys.path.insert(0, str(Path(__file__).parent))
from _docker_execution_watchdog import HardDeadlineElapsed, arm, expired  # noqa: E402


class CancelledBeforeStart(Exception):
    """The trusted supervisor was stopped before user execution."""


def _wait_for_host(request, deadline, cutoff, stopped):
    if request["host_guard"] != "pid1-usr1.v1" or cutoff is None:
        raise OSError("Unsupported host guard.")
    released = []
    signal.signal(signal.SIGUSR1, lambda *_: released.append(True))
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
    # A separate stderr record is visible only to the trusted host. Until
    # release PID 1 is the sole process in this private namespace.
    print("optpilot.waiting-for-host.v1", file=sys.stderr, flush=True)
    while not released:
        if stopped:
            raise CancelledBeforeStart
        if expired(deadline, cutoff):
            raise HardDeadlineElapsed
        time.sleep(.01)
    signal.signal(signal.SIGUSR1, signal.SIG_DFL)
    if stopped:
        raise CancelledBeforeStart
    if expired(deadline, cutoff):
        raise HardDeadlineElapsed
    print("optpilot.host-released.v1", time.time_ns(), file=sys.stderr, flush=True)


def _child(deadline, cutoff):
    os.setgroups([])
    os.setgid(65532)
    os.setuid(65532)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError("Cannot enforce no-new-privileges.")
    with open("/proc/self/status", encoding="ascii") as stream:
        status = dict(line.split(":", 1) for line in stream if ":" in line)
    if (os.getuid() != 65532 or os.getgid() != 65532 or os.getgroups()
            or status["NoNewPrivs"].strip() != "1"):
        raise OSError("Child identity could not be confirmed.")
    if any(int(status[name].strip(), 16) for name in ("CapInh", "CapPrm", "CapEff", "CapAmb")):
        raise OSError("Child retained usable capabilities.")
    # A delayed fork may cross the cooperative cutoff. Never start authored
    # code in that case, even if setup was admitted just before the cutoff.
    if expired(deadline, cutoff):
        raise OSError("Program launch exceeded its time window.")


def main():
    with open("/optpilot/runtime/request.json", encoding="utf-8") as stream:
        request = json.load(stream)
    limit = request["max_output_bytes"]
    result = {"exit_code": None, "stdout": "", "stderr": "", "stdout_bytes": 0, "stderr_bytes": 0,
              "stdout_truncated": False, "stderr_truncated": False, "timed_out": False,
              "cancelled": False, "launch_error": None}
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(True))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(True))
    captures = {"stdout": bytearray(), "stderr": bytearray()}
    environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/work", "TMPDIR": "/work",
                   "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8",
                   "OPTPILOT_RESOURCES": json.dumps(request["resources"], separators=(",", ":"))}
    process = deadline = channel = None
    try:
        deadline, cutoff = arm(request, cleanup_seconds=3.0)
        if "host_guard" in request:
            _wait_for_host(request, deadline, cutoff, stopped)
        if "procedure_channel" in request:
            from _docker_execution_procedure import Channel

            if request.get("host_guard") != "pid1-usr1.v1" or request["procedure_channel"] != "isolated-stdio.v1":
                raise OSError("The isolated Procedure requires the original host guard.")
            channel = Channel()
            environment.update(PYTHONUNBUFFERED="1", OPTPILOT_WORKDIR="/work")
        process = subprocess.Popen(request["command"], cwd="/optpilot/source", env=environment,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   close_fds=True, start_new_session=True, preexec_fn=lambda: _child(deadline, cutoff), bufsize=0)
        selector = selectors.DefaultSelector()
        for name in ("stdin", "stdout", "stderr"):
            pipe = getattr(process, name)
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_WRITE if name == "stdin" else selectors.EVENT_READ, name)
        pending = memoryview(request["stdin"].encode("utf-8"))
        delivery = None
        killed = None
        while selector.get_map() or (channel is not None and process.poll() is None):
            if channel is not None and process.poll() is None:
                channel.serve()
                if not pending and channel.pending and not process.stdin.closed:
                    delivery, data = channel.pending[0]
                    pending = memoryview(data)
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            overdue = expired(deadline, cutoff)
            over = result["stdout_truncated"] or result["stderr_truncated"]
            if killed is None and (overdue or over or stopped or process.poll() is not None):
                result["timed_out"] = result["timed_out"] or (overdue and process.poll() is None)
                result["cancelled"] = bool(stopped) and process.poll() is None
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                killed = time.monotonic()
            if killed is not None and time.monotonic() - killed > 1:
                # Escaped descendants cannot keep the guardian alive. Docker
                # tears down the PID namespace when this init exits.
                result["launch_error"] = "pipes_remained_open"
                break
            for key, _ in selector.select(0.02):
                name, pipe = key.data, key.fileobj
                if name == "stdin":
                    try:
                        count = os.write(pipe.fileno(), pending[:65536]) if pending else 0
                        pending = pending[count:]
                    except BrokenPipeError:
                        pending = memoryview(b"")
                        if channel is not None:
                            selector.unregister(pipe)
                            pipe.close()
                            continue
                    if not pending:
                        selector.unregister(pipe)
                        if channel is None:
                            pipe.close()
                        elif delivery is not None:
                            channel.delivered = delivery
                            channel.pending.popleft()
                            delivery = None
                else:
                    data = os.read(pipe.fileno(), 8192)
                    if not data:
                        selector.unregister(pipe)
                        pipe.close()
                        continue
                    if channel is not None and name == "stdout":
                        channel.receive_stdout(data)
                        continue
                    result[name + "_bytes"] += len(data)
                    captures[name].extend(data[:max(0, limit - len(captures[name]))])
                    result[name + "_truncated"] = result[name + "_bytes"] > limit
        selector.close()
        if channel is not None and channel.fragments:
            result["launch_error"] = "unterminated_procedure_frame"
        # A child closing all pipes is still a running child, not a result.
        while process.poll() is None:
            if stopped or expired(deadline, cutoff):
                result["cancelled"] = bool(stopped)
                result["timed_out"] = result["timed_out"] or not stopped
                os.killpg(process.pid, signal.SIGKILL)
                break
            time.sleep(0.02)
        result["exit_code"] = process.wait(timeout=2)
    except HardDeadlineElapsed:
        result["timed_out"] = True
    except CancelledBeforeStart:
        result["cancelled"] = True
    except Exception as error:
        result["launch_error"] = "launch_or_capture_failed"
        # Keep diagnostics separate from the authored program's output.
        # Avoid exception messages, which can contain private paths or input.
        print(type(error).__name__, getattr(error, "errno", None), file=sys.stderr, flush=True)
        if isinstance(error, OSError) and deadline is None:
            code = {"A private Linux PID 1 guardian is required.": "guardian_identity",
                    "Hard deadline kernel clock proof differs.": "clock_mismatch",
                    "Absolute realtime watchdog is unavailable.": "timer_create",
                    "Absolute realtime watchdog could not be armed.": "timer_settime"}
            print(code.get(error.strerror or str(error), "watchdog_setup"), file=sys.stderr, flush=True)
        if deadline is not None and process is None and expired(deadline, cutoff):
            result["timed_out"] = True
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
    if channel is not None:
        channel.close()
    for name in captures:
        try:
            result[name] = captures[name].decode("utf-8")
        except UnicodeDecodeError:
            # Never turn invalid bytes into a different, seemingly valid JSON value.
            result["launch_error"] = "invalid_utf8"
    envelope = {"value": result,
                "raw_stdout_base64": base64.b64encode(captures["stdout"]).decode("ascii"),
                "raw_stderr_base64": base64.b64encode(captures["stderr"]).decode("ascii")}
    print(json.dumps(envelope, ensure_ascii=True, allow_nan=False, separators=(",", ":")), flush=True)
    return 124 if result["timed_out"] else 130 if result["cancelled"] else int(
        result["exit_code"] != 0 or result["launch_error"] is not None
        or result["stdout_truncated"] or result["stderr_truncated"])


if __name__ == "__main__":
    sys.exit(main())
