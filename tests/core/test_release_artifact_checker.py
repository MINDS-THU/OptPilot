"""The release checker proves licence and Python distribution boundaries."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.check_release_artifacts import (
    CORE_REQUIRED_SDIST_ENTRIES,
    CORE_REQUIRED_WHEEL_ENTRIES,
    _check_core_artifacts,
    _check_sdist,
    _check_wheel,
)


class ReleaseArtifactCheckerTest(unittest.TestCase):
    def test_retired_command_adapter_cannot_leak_into_new_distributions(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "src/optpilot/_starter/document_search").mkdir(parents=True)
            wheel = root / "optpilot-1-py3-none-any.whl"
            sdist = root / "optpilot-1.tar.gz"
            path = "optpilot/_retired_cli.py"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr(path, "")
            with tarfile.open(sdist, "w:gz") as archive:
                archive.addfile(tarfile.TarInfo(f"optpilot-1/src/{path}"))

            errors = _check_core_artifacts(root, root, "1")
            self.assertIn(f"{wheel.name} contains forbidden entry: {path}", errors)
            self.assertIn(f"{sdist.name} contains forbidden entry: src/{path}", errors)

    def test_guarded_runtime_is_required_even_when_missing_from_the_checkout(self) -> None:
        # No Python files in this checkout. The module discovery pass cannot
        # supply the worker, its file-based bridge, or their recovery imports.
        missing = {
            "optpilot/_guarded_settlement.py",
            "optpilot/_guarded_batch_adapter.py",
            "optpilot/_batch_adapter_guarded.py",
            "optpilot/_batch_adapter_guarded_bridge.py",
            "optpilot/_batch_adapter_host.py",
            "optpilot/_batch_runner.py",
            "optpilot/batch_adapter_runtime.py",
        }
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "src/optpilot/_starter/document_search").mkdir(parents=True)
            wheel = root / "optpilot-1-py3-none-any.whl"
            sdist = root / "optpilot-1.tar.gz"
            with zipfile.ZipFile(wheel, "w") as archive:
                for entry in CORE_REQUIRED_WHEEL_ENTRIES - missing:
                    archive.writestr(entry, "")
                archive.writestr("optpilot-1.dist-info/licenses/LICENSE", "")
                archive.writestr("optpilot-1.dist-info/METADATA", "Version: 1\n")
                archive.writestr("optpilot-1.dist-info/entry_points.txt", "optpilot = optpilot.cli:main\n")
            with tarfile.open(sdist, "w:gz") as archive:
                for entry in CORE_REQUIRED_SDIST_ENTRIES - {f"src/{name}" for name in missing}:
                    archive.addfile(tarfile.TarInfo(f"optpilot-1/{entry}"))

            self.assertCountEqual(
                _check_core_artifacts(root, root, "1"),
                [
                    f"{archive.name} is missing required entry: {prefix}{name}"
                    for archive, prefix in ((wheel, ""), (sdist, "src/"))
                    for name in missing
                ],
            )

    def test_clock_modules_are_required_even_when_missing_from_the_checkout(self) -> None:
        for module in (
            "_docker_execution_watchdog",
            "_docker_execution_clock",
            "_docker_execution_supervisor",
            "_docker_execution_host_guard",
            "_docker_execution_procedure",
            "_docker_execution_procedure_host",
            "_procedure_broker",
            "_procedure_contract",
            "_procedure_store",
            "procedure_runtime",
            "procedure_services",
            "_evaluation_execution_deadlines",
        ):
            self.assertIn(f"optpilot/{module}.py", CORE_REQUIRED_WHEEL_ENTRIES)
            self.assertIn(f"src/optpilot/{module}.py", CORE_REQUIRED_SDIST_ENTRIES)

    def test_new_nested_python_modules_must_ship_in_both_distributions(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            package = root / "src/optpilot"
            (package / "_starter/document_search").mkdir(parents=True)
            (package / "sdk").mkdir()
            (package / "sdk/new_callback.py").write_text("", encoding="utf-8")
            (package / "sdk/backup.py.orig").write_text("", encoding="utf-8")
            with zipfile.ZipFile(root / "optpilot-1-py3-none-any.whl", "w"):
                pass
            with tarfile.open(root / "optpilot-1.tar.gz", "w:gz"):
                pass
            errors = _check_core_artifacts(root, root, "1")
            self.assertEqual(sum("sdk/new_callback.py" in e for e in errors), 2)
            self.assertFalse(any("backup.py.orig" in e for e in errors))

    def test_core_requires_simcraft_and_its_callback_adapter_without_the_sdk(self) -> None:
        for name in (
            "simcraft.py",
            "simcraft_service.py",
            "_simcraft_project.py",
            "_simcraft_callback.py",
            "evaluation_simulation.py",
            "sdk/callback_adapter.py",
            "schemas/definition-v1.schema.json",
        ):
            with self.subTest(name=name):
                self.assertIn(f"optpilot/{name}", CORE_REQUIRED_WHEEL_ENTRIES)
                self.assertIn(f"src/optpilot/{name}", CORE_REQUIRED_SDIST_ENTRIES)

    def test_wheel_requires_the_declared_licence_payload(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            missing = root / "demo-1-py3-none-any.whl"
            complete = root / "complete-1-py3-none-any.whl"
            for path, include_license in ((missing, False), (complete, True)):
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("demo-1.dist-info/METADATA", "Version: 1\n")
                    archive.writestr("demo-1.dist-info/entry_points.txt", "")
                    if include_license:
                        archive.writestr(
                            "demo-1.dist-info/licenses/LICENSE", "licence text\n"
                        )

            missing_errors = _check_wheel(
                missing,
                required=set(),
                forbidden_prefixes=(),
                metadata_name="demo",
                version="1",
                required_entry_points=(),
            )
            complete_errors = _check_wheel(
                complete,
                required=set(),
                forbidden_prefixes=(),
                metadata_name="demo",
                version="1",
                required_entry_points=(),
            )

        self.assertEqual(
            missing_errors,
            [
                "demo-1-py3-none-any.whl is missing "
                "demo-1.dist-info/licenses/LICENSE"
            ],
        )
        self.assertEqual(complete_errors, [])

    def test_core_sdist_requires_license_and_excludes_the_desktop(
        self,
    ) -> None:
        self.assertIn("LICENSE", CORE_REQUIRED_SDIST_ENTRIES)
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "optpilot-1.tar.gz"
            payload = b"from __future__ import annotations\n"
            member = tarfile.TarInfo(
                "optpilot-1/desktop/src/main/index.ts"
            )
            member.size = len(payload)
            with tarfile.open(path, "w:gz") as archive:
                archive.addfile(member, io.BytesIO(payload))

            errors = _check_sdist(
                path,
                required=set(),
                forbidden_prefixes=("desktop/",),
            )

        self.assertEqual(
            errors,
            [
                "optpilot-1.tar.gz contains forbidden entry: "
                "desktop/src/main/index.ts"
            ],
        )


if __name__ == "__main__":
    unittest.main()
