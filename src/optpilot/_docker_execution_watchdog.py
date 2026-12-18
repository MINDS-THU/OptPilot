"""Linux PID 1 backstop shared by the two immutable Docker guardians.

Only the supervisor arms timers. No thread, interpreter callback, socket,
controller heartbeat or user program participates in the final stop. The kernel
delivers SIGALRM to a native _exit(int) handler. The death of PID 1 tears down
its private PID namespace, including processes outside the child's session.
This is an execution mechanism. It does not establish a shared kernel clock,
prove timely scheduling or certify a distributed Evaluation.
"""

import ctypes
import math
import os
from pathlib import Path
import signal
import sys
import time


# Normal cleanup should finish before the second, irreversible stop. Both
# thresholds precede the original Unix deadline. Never grant time beyond it.
HARD_STOP_MARGIN_SECONDS = 2.0
NAMESPACE_MARGIN_SECONDS = 1.0


class HardDeadlineElapsed(Exception):
    """The absolute cutoff was reached before a program could be admitted."""


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _Itimerspec(ctypes.Structure):
    _fields_ = [("it_interval", _Timespec), ("it_value", _Timespec)]


def _absolute_alarm(libc, at):
    # TIMER_ABSTIME counts queue delay and reacts to CLOCK_REALTIME changes.
    # A null sigevent selects SIGALRM. The kernel owns the timer until exit.
    if ctypes.sizeof(ctypes.c_long) != 8 or not 0 < at < 9223372036:
        raise OSError("Unsupported absolute alarm clock range or ABI.")
    seconds = int(at)
    timer = ctypes.c_void_p()
    spec = _Itimerspec(_Timespec(0, 0), _Timespec(seconds, int((at - seconds) * 1_000_000_000)))
    libc.timer_create.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    libc.timer_create.restype = ctypes.c_int
    libc.timer_settime.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_Itimerspec), ctypes.c_void_p]
    libc.timer_settime.restype = ctypes.c_int
    if libc.timer_create(time.CLOCK_REALTIME, None, ctypes.byref(timer)) != 0:
        raise OSError(ctypes.get_errno(), "Absolute realtime watchdog is unavailable.")
    if libc.timer_settime(timer, 1, ctypes.byref(spec), None) != 0:
        raise OSError(ctypes.get_errno(), "Absolute realtime watchdog could not be armed.")


def _install_exit_handler(libc):
    # Both signal handlers and POSIX _exit have the signature void(int).
    # Pass a libc function pointer directly, never a ctypes Python trampoline.
    # CPython's signal table is deliberately uninvolved. The handler runs even
    # when the interpreter cannot run bytecode or release the GIL.
    libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]
    libc.signal.restype = ctypes.c_void_p
    native_exit = ctypes.cast(libc._exit, ctypes.c_void_p)
    if libc.signal(signal.SIGALRM, native_exit) == ctypes.c_void_p(-1).value:
        raise OSError("Cannot install the native termination handler.")
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})


def arm(config, *, cleanup_seconds):
    """Before fork, bound setup, execution and any stuck collection.

    The relative timeout belongs to this program only. Its extra cleanup
    allowance never extends an independently armed absolute stop.
    """
    if sys.platform != "linux" or os.getpid() != 1 or os.geteuid() != 0:
        raise OSError("A private Linux PID 1 guardian is required.")
    timeout = config["timeout_seconds"]
    if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("A positive finite program timeout is required.")
    cutoff = None
    if "hard_deadline" in config:
        proof = config["hard_clock"]
        if (proof["kind"] != "linux-kernel-realtime.v1"
                or Path("/proc/sys/kernel/random/boot_id").read_text().strip() != proof["boot_id"]
                or Path("/proc/self/ns/time").stat().st_ino != proof["time_namespace"]):
            raise OSError("Hard deadline kernel clock proof differs.")
        cutoff = config["hard_deadline"] - HARD_STOP_MARGIN_SECONDS
        if time.time() >= cutoff:
            raise HardDeadlineElapsed
    libc = ctypes.CDLL(None, use_errno=True)
    _install_exit_handler(libc)
    if cutoff is not None:
        _absolute_alarm(libc, config["hard_deadline"] - NAMESPACE_MARGIN_SECONDS)
    deadline = time.monotonic() + timeout
    signal.setitimer(signal.ITIMER_REAL, timeout + cleanup_seconds)
    if cutoff is not None and time.time() >= cutoff:
        raise HardDeadlineElapsed
    return deadline, cutoff


def expired(deadline, cutoff):
    return time.monotonic() >= deadline or (cutoff is not None and time.time() >= cutoff)


def retain_evidence():
    """Disarm a duplex service's *relative* timer only after durable cleanup."""
    signal.setitimer(signal.ITIMER_REAL, 0.0)
