"""Checks for the public queue demo's scope before a sealed artifact is staged."""

from pathlib import Path, PurePosixPath
import runpy
import unittest


CORE = Path(__file__).resolve().parents[2]
scan_build_paths = runpy.run_path(str(CORE / "catalog/simcraft_queue/stage_recorded_demo.py"))["scan_build_paths"]


class RecordedDemoTest(unittest.TestCase):
    def test_synthetic_build_locations_are_allowed(self):
        scratch = PurePosixPath("/private/tmp/optpilot-public-queue.1234abcd")
        scan_build_paths(
            b'{"path":"/tmp/optpilot-public-queue.1234abcd/sdk/bin/python",'
            b'"state":"/private/tmp/optpilot-public-queue.1234abcd/capture/work"}',
            scratch,
        )

    def test_paths_outside_the_synthetic_build_are_rejected(self):
        scratch = PurePosixPath("/tmp/optpilot-public-queue.aabbccdd")
        for path in (
            b"/Users/classroom/project",
            b"/home/runner/secret",
            b"/root/config",
            b"/private/var/folders/ab/capture",
            b"/tmp/optpilot-public-queue.aabbccdd-not-the-build/file",
            b"/tmp/user-project",
            rb"C:\\Users\\student\\project",
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "unexpected host path"):
                scan_build_paths(b"record\x00" + path, scratch)
