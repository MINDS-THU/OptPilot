"""Bounded worker pipes and owned process-tree lifetimes (stdlib only).

This module is also bundled with the standalone SSH worker. It is a lifecycle
boundary for trusted code, not a sandbox against deliberately escaping code.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import selectors
import signal
import subprocess
import threading
import time

MAX_OUTPUT = 8 * 1024 * 1024 + 256 * 1024
LOG_TAIL = 16000


class _Capture:
    def __init__(self, limit, *, tail=False):
        self.limit, self.tail = limit, tail
        self.data = bytearray()
        self.total = 0
        self.exceeded = False
        self.first_line = None
        self.lock = threading.Lock()

    def add(self, chunk):
        with self.lock:
            self.total += len(chunk)
            if self.tail:
                self.data.extend(chunk)
                del self.data[: -self.limit]
            else:
                self.data.extend(chunk[: max(0, self.limit - len(self.data))])
                self.exceeded = self.total > self.limit
                if self.first_line is None:
                    end = self.data.find(b"\n", 0, 128 * 1024)
                    if end >= 0:
                        self.first_line = bytes(self.data[:end])

    def value(self):
        with self.lock:
            return bytes(self.data)


@dataclass
class ProcessOutput:
    returncode: int
    stdout: bytes
    stderr: bytes
    stderr_bytes: int

    @property
    def logs(self):
        omitted = max(0, self.stderr_bytes - len(self.stderr))
        prefix = f"[OptPilot: {omitted} earlier log bytes omitted]\n" if omitted else ""
        return prefix + self.stderr.decode("utf-8", "replace")


class ProcessTree:
    """Start a new POSIX group, or assign a suspended Windows child to a job."""

    def __init__(self, command, **options):
        self.job = None
        self.closed = False
        if os.name == "nt":
            try:
                from ._windows_job import WindowsJob
            except ImportError:  # standalone SSH bundle / worker helper
                from _windows_job import WindowsJob
            self.job = WindowsJob()
            options["creationflags"] = options.get("creationflags", 0) | 0x00000004
        else:
            options["start_new_session"] = True
        try:
            self.process = subprocess.Popen(command, **options)
            if self.job is not None:
                self.job.assign_and_resume(self.process)
        except BaseException:
            try:
                if self.job is not None:
                    self.job.close()
            finally:
                if hasattr(self, "process"):
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait(timeout=5)
                    for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                        if pipe is not None:
                            pipe.close()
            raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.job is not None:
            self.job.close()
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait(timeout=5)


def run_process(
    command,
    *,
    input=b"",
    cwd=None,
    timeout,
    check=None,
    on_launch=None,
    on_first_line=None,
    stdout_limit=MAX_OUTPUT,
    stderr_limit=LOG_TAIL,
    env=None,
):
    """Capture bounded stdout and a stderr tail, including on exceptional exit.

    Callbacks run on the calling thread, so they may checkpoint a SQLite record.
    A worker exiting does not imply its descendants have closed inherited pipes:
    the tree is closed on normal exit too, before joining the pipe readers.
    """
    tree = ProcessTree(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    process = tree.process
    stdout, stderr = _Capture(stdout_limit), _Capture(stderr_limit, tail=True)
    stopping = threading.Event()
    errors = []

    def read(pipe, capture):
        selector = None
        try:
            if os.name == "posix":
                # select.select cannot handle descriptors >= FD_SETSIZE. A
                # long-lived controller may own many unrelated open files.
                selector = selectors.DefaultSelector()
                selector.register(pipe, selectors.EVENT_READ)
            while not stopping.is_set():
                if selector is not None and not selector.select(timeout=0.1):
                    continue
                chunk = os.read(pipe.fileno(), 8192)
                if not chunk:
                    break
                capture.add(chunk)
        except (OSError, ValueError) as error:
            if not stopping.is_set():
                errors.append(error)
        finally:
            if selector is not None:
                selector.close()

    def write():
        try:
            view = memoryview(input)
            while view and not stopping.is_set():
                count = os.write(process.stdin.fileno(), view[:65536])
                view = view[count:]
        except (BrokenPipeError, OSError, ValueError):
            pass  # Early worker exit is reported with its bounded output.
        finally:
            process.stdin.close()

    readers = [
        threading.Thread(target=read, args=(pipe, capture), daemon=True)
        for pipe, capture in ((process.stdout, stdout), (process.stderr, stderr))
    ]
    writer = threading.Thread(target=write, daemon=True)
    for thread in (*readers, writer):
        thread.start()
    first_reported = False

    def notify_first():
        nonlocal first_reported
        if not first_reported and stdout.first_line is not None:
            first_reported = True
            if on_first_line:
                on_first_line(stdout.first_line)

    failure = None
    deadline = time.monotonic() + timeout
    try:
        if on_launch:
            on_launch(process.pid)
        while True:
            notify_first()
            if stdout.exceeded:
                raise ValueError(f"Worker output exceeded the {stdout_limit}-byte limit.")
            if errors:
                raise OSError(f"Worker pipe failed: {errors[0]}")
            if check:
                check()
            if process.poll() is not None:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Worker exceeded {timeout} seconds.")
            time.sleep(0.03)
    except BaseException as error:
        failure = error
    finally:
        try:
            tree.close()
        except BaseException as error:
            failure = failure or error
        # Descendants have been terminated; consume the finite remaining pipe
        # data, then bound cleanup even if a POSIX child deliberately detached.
        for thread in (*readers, writer):
            thread.join(timeout=2)
        stopping.set()
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()
        for thread in readers:
            thread.join(timeout=0.2)
    output = ProcessOutput(process.returncode, stdout.value(), stderr.value(), stderr.total)
    try:
        notify_first()
    except BaseException as error:
        failure = failure or error
    if stdout.exceeded and failure is None:
        failure = ValueError(f"Worker output exceeded the {stdout_limit}-byte limit.")
    if failure is not None:
        failure.worker_logs = output.logs
        raise failure
    return output
