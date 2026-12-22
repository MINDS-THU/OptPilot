"""Exercise the public doctor command without installing any optional wheels."""

from contextlib import redirect_stdout
from importlib import metadata
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from optpilot import _simcraft_diagnostics as preflight
from optpilot.cli import main


class WorkbenchDiagnostics(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "private-project"
        self.root.mkdir()
        self.site = self.base / "site"
        self.workbench = self.root / "workbench.json"
        self.config = {"entrypoint": "model:build", "optpilot": {"id": "demo", "runtime": "simcraft-physics-1"}}
        self.save()
        (self.root / "model.py").write_text("raise RuntimeError('model must not run')")
        self.missing = set()
        for module in ("simcraft_worlds", "mesa", "mujoco", "numpy", "aiohttp"):
            package = self.site / module
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("raise RuntimeError('no imports')")
        env = patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.base / "absent")})
        env.start()
        self.addCleanup(env.stop)
        # Keep other importlib users, including Core package checks, unmodified.
        for name, replacement in (
            ("metadata", SimpleNamespace(distribution=self.distribution,
                                         PackageNotFoundError=metadata.PackageNotFoundError)),
            ("util", SimpleNamespace(find_spec=self.find_spec)),
        ):
            mock = patch.object(preflight, name, replacement)
            mock.start()
            self.addCleanup(mock.stop)

    def save(self):
        self.workbench.write_text(json.dumps(self.config))

    def distribution(self, name):
        if name in self.missing:
            raise metadata.PackageNotFoundError("private-error")
        return SimpleNamespace(version="0.2.0a1", locate_file=self.site.joinpath)

    def find_spec(self, name):
        return SimpleNamespace(origin=str(self.site / name / "__init__.py"))

    def report(self, *, success=True, args=None):
        output = StringIO()
        if args is None:
            args = ["--project", str(self.root)]
        before = set(self.base.rglob("*"))
        with redirect_stdout(output), patch("optpilot._worker_process.run_process") as spawn:
            status = main(["doctor", "--json", *args])
        spawn.assert_not_called()
        self.assertEqual(set(self.base.rglob("*")), before)
        self.assertNotIn("private-", output.getvalue())
        self.assertNotIn(str(self.base), output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual((status, report["ok"]), (int(not success), success), output.getvalue())
        return {r["name"]: r for r in report["checks"]}

    def test_desktop_workbench_in_cwd_reports_all_missing_packages(self):
        self.missing.update(["mesa", "mujoco", "simcraft-worlds"])
        with patch("optpilot.cli.Path.cwd", return_value=self.root):
            rows = self.report(success=False, args=[])
        self.assertEqual({name for name, row in rows.items() if row["status"] == "error"}, self.missing)
        self.assertEqual(rows["mesa"]["code"], "missing-metadata")

    def test_check_does_not_import_project_or_start_services(self):
        rows = self.report()
        self.assertEqual(rows["simcraft-workbench"]["status"], "ok")
        self.assertEqual(rows["experiments"]["code"], "uninitialized")
        self.assertIn("controls", rows["simcraft-scope"]["untested"])
        self.assertIn("commit", rows["simcraft-scope"]["untested"])

    def test_shadowed_or_incomplete_packages_fail_even_with_metadata(self):
        (self.site / "mesa" / "__init__.py").unlink()
        with patch.object(preflight.util, "find_spec", side_effect=lambda name:
                          SimpleNamespace(origin=str(self.root / "model.py"))
                          if name == "simcraft_worlds" else self.find_spec(name)):
            rows = self.report(success=False)
        self.assertEqual(rows["simcraft-worlds"]["code"], "invalid-package")
        self.assertEqual(rows["mesa"]["code"], "invalid-package")

    def test_live_view_requires_declared_assets_and_warns_about_missing_trial(self):
        self.config["optpilot"]["live"] = {"server": "server.py", "page": "view.html"}
        self.save()
        (self.root / "server.py").write_text("raise RuntimeError('no server')")
        (self.root / "view.html").write_text('<script src="private-asset.js"></script>')
        (self.root / "private-asset.js").touch()
        self.assertEqual(self.report(success=False)["simcraft-workbench"]["code"], "invalid-workbench")
        self.config["optpilot"]["live"]["files"] = ["*.js"]
        self.save()
        self.assertEqual(self.report()["simcraft-interaction"]["code"], "missing-interaction")

    def test_ledger_remnants_block_saving_but_empty_store_allows_first_save(self):
        store = self.root / ".optpilot" / "experiments"
        store.mkdir(parents=True)
        (store.parent / "definition-v1").touch()
        self.assertEqual(self.report()["experiments"]["code"], "uninitialized")
        (store / "experiments.sqlite3-wal").touch()
        self.assertEqual(self.report(success=False)["experiments"]["code"], "ledger_missing")
        os.link(self.root / "model.py", store / "experiments.sqlite3")
        self.assertEqual(self.report(success=False)["experiments"]["code"], "invalid-ledger")

    def test_standalone_sdk_checks_and_explicit_physics_preflight(self):
        self.config.pop("optpilot")
        self.save()
        self.missing.add("mesa")
        self.assertNotIn("mesa", self.report())
        with patch("optpilot.cli.Path.cwd", return_value=self.base):
            self.assertEqual(self.report(args=[])["simcraft-scope"]["code"], "not-requested")
            self.assertEqual(self.report(args=["--simcraft"], success=False)["mesa"]["status"], "error")
        self.missing.add("simcraft-worlds")
        self.assertEqual(self.report(success=False)["simcraft-worlds"]["status"], "error")
        self.missing.clear()
        for entry in ("../private-entry:build", "sys:build", "missing:build"):
            with self.subTest(entry=entry):
                self.config["entrypoint"] = entry
                self.save()
                self.assertEqual(self.report(success=False)["simcraft-workbench"]["status"], "error")

    def test_corrupt_or_missing_workbench_fails_without_data_leaks(self):
        for data in [b'{"name":"private-info"', b'{"optpilot":{"runtime":"private-mode"}}', b'[' * 2000]:
            self.workbench.write_bytes(data)
            self.assertEqual(self.report(success=False)["simcraft-workbench"]["code"], "invalid-workbench")
        self.workbench.unlink()
        rows = self.report(success=False, args=["--project", str(self.root), "--simcraft"])
        self.assertEqual(rows["simcraft-workbench"]["status"], "error")
