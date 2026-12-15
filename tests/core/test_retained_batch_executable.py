from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

from optpilot.realm.local_process_supervisor import ProcessLaunchRequest
from optpilot.retained_batch_runtime import _real_executable


@unittest.skipUnless(os.name == "posix", "retained workers require POSIX")
class RetainedBatchExecutableTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-executable-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.interpreter = Path(sys.executable).resolve(strict=True)
        self.executable = self._venv_executable(self.root / "core" / ".venv")

    def _venv_executable(self, root: Path) -> Path:
        executable = root / "bin" / "python"
        executable.parent.mkdir(parents=True)
        executable.symlink_to(self.interpreter)
        return executable

    def test_preserves_virtualenv_executable_symlink(self) -> None:
        selected = _real_executable(self.executable)
        self.assertEqual(selected, self.executable)
        self.assertTrue(selected.is_symlink())
        self.assertNotEqual(selected, self.interpreter)

    def test_normalizes_parent_components_for_recovery_request_identity(self) -> None:
        sibling = self.root / "desktop"
        sibling.mkdir()
        alias = sibling / ".." / "core" / ".venv" / "bin" / "python"
        selected = _real_executable(alias)
        self.assertEqual(selected, self.executable)
        self.assertTrue(selected.is_symlink())

        def request(executable: Path) -> ProcessLaunchRequest:
            return ProcessLaunchRequest(
                argv=(
                    str(executable),
                    "-m",
                    "optpilot.retained_batch_worker",
                    "/control/worker-init.json",
                ),
                cwd="/control",
                env={"PYTHONUNBUFFERED": "1"},
            )

        self.assertEqual(request(selected).digest, request(self.executable).digest)

    def test_preserves_unambiguous_symlinked_virtualenv_directory(self) -> None:
        alias = self.root / "venv-alias"
        alias.symlink_to(self.executable.parent.parent, target_is_directory=True)
        invoked = alias / "bin" / "python"
        self.assertEqual(_real_executable(invoked), invoked)

    def test_rejects_parent_symlink_normalization_that_selects_another_venv(self) -> None:
        # Both virtualenv executables point to the same interpreter, so checking
        # only their fully resolved targets would miss a changed venv prefix.
        first = self._venv_executable(self.root / "first")
        second = self._venv_executable(self.root / "second")
        (second.parent.parent / "child").mkdir()
        jump = first.parent.parent / "jump"
        jump.symlink_to(second.parent.parent / "child", target_is_directory=True)
        invoked = jump / ".." / "bin" / "python"
        self.assertEqual(invoked.resolve(strict=True), first.resolve(strict=True))
        with self.assertRaisesRegex(ValueError, "ambiguous parent components"):
            _real_executable(invoked)


if __name__ == "__main__":
    unittest.main()
