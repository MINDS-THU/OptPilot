"""Real pipe pressure and process-tree cleanup; also runs on Windows CI."""
import os
from pathlib import Path
import sys
import tempfile
import time
import tracemalloc
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from optpilot._worker_process import run_process


class WorkerProcessTests(unittest.TestCase):
    def command(self, code):
        return [sys.executable, "-I", "-u", "-c", code]

    def test_windows_resume_rejects_additional_suspension_and_closes_temporary_handles(self):
        from optpilot._windows_job import WindowsJob
        for previous in (0, 1, 2):
            with self.subTest(previous=previous):
                def first(snapshot, entry):
                    entry._obj.th32OwnerProcessID = 77
                    entry._obj.th32ThreadID = 88
                    return True
                job = WindowsJob.__new__(WindowsJob)
                job.handle = 10
                job.kernel = SimpleNamespace(
                    AssignProcessToJobObject=Mock(return_value=True),
                    CreateToolhelp32Snapshot=Mock(return_value=11),
                    Thread32First=Mock(side_effect=first), Thread32Next=Mock(return_value=False),
                    OpenThread=Mock(return_value=12), ResumeThread=Mock(return_value=previous),
                    CloseHandle=Mock(return_value=True),
                )
                process = SimpleNamespace(pid=77, _handle=13)
                if previous == 1:
                    job.assign_and_resume(process)
                else:
                    with self.assertRaisesRegex(OSError, "exactly one"):
                        job.assign_and_resume(process)
                self.assertEqual([call.args[0] for call in job.kernel.CloseHandle.call_args_list], [12, 11])

    @unittest.skipUnless(os.name == "posix", "POSIX descriptor selector boundary")
    def test_worker_pipes_above_select_fd_set_limit_are_drained(self):
        import resource
        if resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 1200:
            self.skipTest("The host descriptor limit is below this high-FD scenario")
        descriptors = []
        try:
            while not descriptors or descriptors[-1] < 1100:
                descriptors.append(os.open(os.devnull, os.O_RDONLY))
            result = run_process(self.command("import sys; print('result'); print('log', file=sys.stderr)"), timeout=10)
            self.assertEqual(result.returncode, 0, result.logs)
            self.assertEqual(result.stdout, b"result\n")
            self.assertEqual(result.stderr, b"log\n")
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    def test_noisy_stderr_is_drained_with_a_bounded_tail(self):
        size = 32 * 1024 * 1024
        tracemalloc.start()
        try:
            result = run_process(self.command(
                "import os\nfor _ in range(4096): os.write(2, b'x'*8192)\n"
                "os.write(2, b'last-log-line')\nos.write(1, b'result\\n')"), timeout=10)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 8 * 1024 * 1024, "Captured logs grew with the 32 MiB stream")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"result\n")
        self.assertEqual(result.stderr_bytes, size + len(b"last-log-line"))
        self.assertLessEqual(len(result.stderr), 16000)
        self.assertTrue(result.logs.endswith("last-log-line"))
        self.assertIn("earlier log bytes omitted", result.logs)

    def test_oversized_stdout_fails_promptly_without_buffering_the_stream(self):
        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, "output exceeded"):
            run_process(self.command("import os\nwhile True: os.write(1,b'x'*8192)"),
                        timeout=10, stdout_limit=32768)
        self.assertLess(time.monotonic() - started, 5)

    def descendant_command(self, directory, *, parent_exits=False):
        heartbeat = str(Path(directory) / "heartbeat")
        child = (
            "import time\nfrom pathlib import Path\n"
            f"p=Path({heartbeat!r})\n"
            "while True:\n p.write_text(str(time.monotonic()))\n time.sleep(.02)\n"
        )
        middle = "import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-u','-c'," + repr(child) + "])\ntime.sleep(30)"
        parent = "import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-u','-c'," + repr(middle) + "])\n"
        parent += "time.sleep(.3)\nprint('parent finished')" if parent_exits else "time.sleep(30)"
        return self.command(parent), Path(heartbeat)

    def assert_stopped(self, heartbeat):
        self.assertTrue(heartbeat.exists(), "The real descendant must run before checking cleanup")
        first = heartbeat.read_text()
        time.sleep(.15)
        self.assertEqual(heartbeat.read_text(), first, "A descendant survived worker cleanup")

    def test_success_closes_descendants_that_keep_output_pipes_open(self):
        with tempfile.TemporaryDirectory() as directory:
            command, heartbeat = self.descendant_command(directory, parent_exits=True)
            started = time.monotonic()
            result = run_process(command, timeout=10)
            self.assertIn(b"parent finished", result.stdout)
            self.assertLess(time.monotonic() - started, 5)
            self.assert_stopped(heartbeat)

    def test_timeout_closes_children_and_grandchildren(self):
        with tempfile.TemporaryDirectory() as directory:
            command, heartbeat = self.descendant_command(directory)
            with self.assertRaises(TimeoutError):
                run_process(command, timeout=.8)
            self.assert_stopped(heartbeat)

    def test_cancellation_closes_children_and_grandchildren(self):
        class Cancelled(RuntimeError):
            pass
        with tempfile.TemporaryDirectory() as directory:
            command, heartbeat = self.descendant_command(directory)
            def check():
                if heartbeat.exists():
                    raise Cancelled("requested cancellation")
            with self.assertRaisesRegex(Cancelled, "requested"):
                run_process(command, timeout=10, check=check)
            self.assert_stopped(heartbeat)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object lifecycle")
    def test_windows_worker_is_in_job_before_its_first_instruction(self):
        result = run_process(self.command(
            "import ctypes\nfrom ctypes import wintypes\n"
            "k=ctypes.WinDLL('kernel32',use_last_error=True)\n"
            "k.GetCurrentProcess.restype=wintypes.HANDLE\n"
            "k.IsProcessInJob.argtypes=[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)]\n"
            "inside=wintypes.BOOL()\nassert k.IsProcessInJob(k.GetCurrentProcess(),None,ctypes.byref(inside))\n"
            "assert inside.value\nprint('assigned')"), timeout=10)
        self.assertEqual(result.returncode, 0, result.logs)
        self.assertEqual(result.stdout.strip(), b"assigned")


if __name__ == "__main__":
    unittest.main()
