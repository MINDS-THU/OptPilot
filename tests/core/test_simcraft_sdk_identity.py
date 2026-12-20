"""Compare SDK identities under both pathlib orderings without installing the SDK."""

from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from optpilot import _simcraft_project


WORKER = Path(__file__).resolve().parents[2] / "catalog/simcraft_queue/simulation/worker.py"
FILES = {
    ".agents/skills/simcraft-simulation/evaluations.md": b"checks",
    ".agents/skills/simcraft-simulation/README.md": b"guide",
    "__init__.py": b"package",
    "queue.py": b"entrypoint",
    "queue/model.py": b"model",
}


def reference_digest():
    digest = sha256()
    for name in sorted(FILES, key=PurePosixPath):
        digest.update(("simcraft_worlds/" + name).encode() + b"\0" + sha256(FILES[name]).digest())
    return digest.hexdigest()


def sdk_fixture(flavor, files):
    # Use real PureWindowsPath comparisons even on POSIX. Only filesystem
    # reads and the optional distribution metadata are supplied by the fixture.
    class Entry(flavor):
        def rglob(self, pattern):
            return (self / name for name in files)

        def is_file(self):
            return True

        def read_bytes(self):
            return files[self.relative_to(package).as_posix()]

        def resolve(self):
            return self

    root = "C:/用户/App Data" if flavor is PureWindowsPath else "/用户/App Data"
    package = Entry(root) / "simcraft_worlds"
    dist = SimpleNamespace(version="0.2.0a1", locate_file=lambda name: package)
    return {
        "Path": Entry,
        "metadata": SimpleNamespace(distribution=lambda name: dist, version=lambda name: "fixture"),
        "util": SimpleNamespace(find_spec=lambda name: SimpleNamespace(origin=package / "__init__.py")),
    }


class SimCraftSDKIdentityTests(unittest.TestCase):
    def test_installer_probe_and_project_registration_keep_the_posix_digest(self):
        probe = runpy.run_path(str(WORKER))["installed_sdk"]
        expected = reference_digest()
        self.assertNotEqual(sorted(FILES, key=PurePosixPath), sorted(FILES, key=PureWindowsPath))
        for flavor in (PureWindowsPath, PurePosixPath):
            fixture = sdk_fixture(flavor, {**FILES, "__pycache__/model.pyc": b"generated"})
            with self.subTest(flavor=flavor), patch.multiple(_simcraft_project, **fixture):
                self.assertEqual(_simcraft_project._sdk_identity()["sha256"], expected)
            with self.subTest(probe=flavor), patch.dict(probe.__globals__, SDK_SHA256=expected, **fixture):
                self.assertEqual(probe()["sdk_sha256"], expected)

    def test_changed_bytes_or_filename_case_still_break_the_pin(self):
        probe = runpy.run_path(str(WORKER))["installed_sdk"]
        expected = reference_digest()
        renamed = {name.replace("README", "readme"): data for name, data in FILES.items()}
        for files in (renamed, {**FILES, "queue.py": b"changed"}):
            fixture = sdk_fixture(PureWindowsPath, files)
            with patch.multiple(_simcraft_project, **fixture):
                self.assertNotEqual(_simcraft_project._sdk_identity()["sha256"], expected)
            with patch.dict(probe.__globals__, SDK_SHA256=expected, **fixture):
                with self.assertRaisesRegex(RuntimeError, "does not match revision"):
                    probe()
