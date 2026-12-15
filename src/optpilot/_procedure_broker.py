"""Detached same-user broker; holds real procedure pipes across controller loss.

This is trusted developer execution, not a sandbox. The broker never invokes a
Core service handler. It only journals the article channel and delivers replies
already durably supplied by the permissioned Core controller.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
import traceback

from ._content_identity import request_digest
from ._docker_execution_resources import snapshot
from ._procedure_contract import request_value
from ._procedure_store import Store, decode
from .sdk.protocol import decode_json


def _signal_child(child, selected_signal):
    """Signal only while our unreaped child still confirms the original leader.

    Darwin can return EPERM for a process group whose leader just exited. A
    real child wait result resolves that race; recorded PIDs alone never do.
    """
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, selected_signal)
    except OSError:
        if child.poll() is not None:
            return
        # Some hosts refuse group signaling while allowing a parent to signal
        # its own unreaped child. Popen owns that child/wait relationship; this
        # does not escalate to signaling an unauthenticated saved PID.
        child.send_signal(selected_signal)


def run(directory, submission, expected_native, expected_request):
    store = Store(directory)
    with store.lock(submission, kind="broker", wait=False) as lock_fd:
        run = store.read(submission)
        if run["native_id"] != expected_native or request_digest(run["request"]) != expected_request:
            raise ValueError("Original broker launch identity differs.")
        if run["phase"] != "broker_intent":
            return 0  # Never repeat a child launch, including after broker death.
        info = os.fstat(lock_fd)
        if run["data"]["broker_lock"] != [info.st_dev, info.st_ino]:
            raise ValueError("Original broker liveness coordinate changed.")
        root = Path(directory) / "runs" / store.coordinate(submission)
        if snapshot(root) != run["data"]["stage"]:
            raise ValueError("Staged procedure/runtime bytes differ before launch.")
        config = decode(store.binding)["config"]
        maximum, stderr_limit = config["max_line_bytes"], config["max_stderr_bytes"]
        # Commit before Popen, so a crash at every later instruction preserves
        # uncertainty and never licenses another physical procedure launch.
        store.update(submission, phase="child_intent", data={"broker_pid": os.getpid()})
        child = None
        stderr, stderr_bytes = bytearray(), 0
        protocol_error, cancelled = None, False
        signal_requested = []
        signal.signal(signal.SIGTERM, lambda *_: signal_requested.append(True))
        signal.signal(signal.SIGINT, lambda *_: signal_requested.append(True))
        selector = selectors.DefaultSelector()
        try:
            program = run["request"]["input"]["program"]
            environment = {"PATH": str(Path(config["python_executable"]).parent) + os.pathsep + os.defpath,
                           "HOME": str(root / "source"), "TMPDIR": str(root / "tmp"),
                           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
                           "OPTPILOT_WORKDIR": str(root / "source")}
            child = subprocess.Popen(program["command"], cwd=root / "source", env=environment,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     close_fds=True, start_new_session=True, bufsize=0)
            store.update(submission, phase="running", started_at=time.time(),
                         data={"status": "running", "child_pid": child.pid})
            for pipe, name in ((child.stdout, "stdout"), (child.stderr, "stderr")):
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            os.set_blocking(child.stdin.fileno(), False)
            pending = bytearray()
            sending = None
            incoming = bytearray()
            last_flush = time.monotonic()
            stopping_at = None
            exit_seen_at = None

            def stop():
                nonlocal stopping_at
                if stopping_at is None and child.poll() is None:
                    _signal_child(child, signal.SIGTERM)
                    stopping_at = time.monotonic()

            while True:
                current = store.read(submission)
                if current["data"]["cancel_requested"] or signal_requested:
                    if child.poll() is None:
                        cancelled = True
                        stop()
                if protocol_error is not None:
                    stop()
                if stopping_at is not None and child.poll() is None and time.monotonic() - stopping_at > 1:
                    _signal_child(child, signal.SIGKILL)
                if child.poll() is not None and exit_seen_at is None:
                    exit_seen_at = time.monotonic()
                    # Do not signal a recorded group after reaping its leader:
                    # a reused PID is not ownership evidence. This developer
                    # host does not promise cleanup of detached descendants.
                if exit_seen_at is None and sending is None and protocol_error is None:
                    with store.database(write=True) as db:
                        item = db.execute("SELECT * FROM outbox WHERE submission=? AND state='pending' "
                                          "ORDER BY sequence LIMIT 1", (submission,)).fetchone()
                        if item is not None:
                            sending = item["sequence"]
                            pending = bytearray(item["frame"].encode() + b"\n")
                            if len(pending) > maximum:
                                raise ValueError("Saved reply exceeds its fixed line bound.")
                            db.execute("UPDATE outbox SET state='sending' WHERE sequence=?", (sending,))
                    if sending is not None:
                        selector.register(child.stdin, selectors.EVENT_WRITE, "stdin")
                for key, _ in selector.select(0.02):
                    name, pipe = key.data, key.fileobj
                    if name == "stdin":
                        try:
                            count = os.write(pipe.fileno(), pending)
                            del pending[:count]
                        except BrokenPipeError:
                            selector.unregister(pipe)
                            pipe.close()
                            protocol_error = protocol_error or "reply_channel_closed"
                            continue
                        if not pending:
                            selector.unregister(pipe)
                            with store.database(write=True) as db:
                                db.execute("UPDATE outbox SET state='sent' WHERE sequence=?", (sending,))
                            sending = None
                    else:
                        data = os.read(pipe.fileno(), 8192)
                        if not data:
                            selector.unregister(pipe)
                            pipe.close()
                            continue
                        if name == "stderr":
                            stderr_bytes += len(data)
                            stderr.extend(data)
                            del stderr[:-stderr_limit]
                        elif protocol_error is None:
                            incoming.extend(data)
                            while b"\n" in incoming:
                                end = incoming.index(b"\n") + 1
                                if end > maximum:
                                    raise ValueError("Procedure request line exceeded its fixed bound.")
                                frame = bytes(incoming[:end])
                                del incoming[:end]
                                try:
                                    request = request_value(decode_json(frame, max_bytes=maximum), maximum=maximum)
                                    store.ingest(submission, request, wire_bytes=len(frame), maximum=maximum)
                                except Exception:
                                    with store.database(write=True) as db:
                                        store.evidence(db, submission, "invalid_service_frame", {
                                            "raw_base64": base64.b64encode(frame).decode()})
                                    raise ValueError("Procedure emitted an invalid service frame.") from None
                            if len(incoming) >= maximum:
                                raise ValueError("Procedure request line exceeded its fixed bound.")
                if time.monotonic() - last_flush > 0.2:
                    store.update(submission, stderr=bytes(stderr), stderr_bytes=stderr_bytes)
                    last_flush = time.monotonic()
                readable = any(key.data in ("stdout", "stderr") for key in selector.get_map().values())
                if exit_seen_at is not None and not readable:
                    if incoming:
                        protocol_error = protocol_error or "unterminated_service_frame"
                    break
                if exit_seen_at is not None and time.monotonic() - exit_seen_at > 1:
                    protocol_error = protocol_error or "descendant_pipes_remained_open"
                    break
            exit_code = child.wait(timeout=2)
        except Exception:
            protocol_error = protocol_error or "launch_or_protocol_failure"
            if child is not None:
                _signal_child(child, signal.SIGKILL)
                try:
                    exit_code = child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    return 1  # No terminal wait proof: leave the launch uncertain.
            else:
                exit_code = None  # Popen confirmed it did not obtain a child.
        finally:
            selector.close()
            if child is not None:
                for pipe in (child.stdin, child.stdout, child.stderr):
                    if not pipe.closed:
                        pipe.close()
        status = "cancelled" if cancelled else "succeeded" if exit_code == 0 and protocol_error is None else "failed"
        store.update(submission, phase="terminal", ended_at=time.time(), stderr=bytes(stderr), stderr_bytes=stderr_bytes,
                     data={"status": status, "exit_code": exit_code, "protocol_error": protocol_error,
                           "cancelled": cancelled})
        return 0


def main():
    if len(sys.argv) != 5:
        return 2
    try:
        return run(*sys.argv[1:])
    except Exception as error:
        # No traceback/config/credentials are written to an unbounded stream.
        # Missing terminal evidence intentionally remains uncertain.
        try:
            store = Store(sys.argv[1])
            with store.database(write=True) as db:
                store.evidence(db, sys.argv[2], "broker_failure", {
                    "error_type": type(error).__name__, "errno": getattr(error, "errno", None),
                    "frames": [{"function": frame.name, "line": frame.lineno,
                                "file": Path(frame.filename).name}
                               for frame in traceback.extract_tb(error.__traceback__)[-8:]]})
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
