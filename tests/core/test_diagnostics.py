"""Diagnostics inspect stores without executing project code or upgrading data."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from optpilot import diagnostics
from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._database_migrations import open_database
from optpilot.cli import main
from optpilot.starter import initialize


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        environment = patch.dict(os.environ, {
            "OPTPILOT_RESOURCE_STORE": str(self.root / "resources"),
            "OPENAI_API_KEY": "diagnostic-test-secret-must-not-appear",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_missing_stores_and_optional_commands_are_informational_and_do_not_create_files(self):
        with patch.object(diagnostics.shutil, "which", return_value=None):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["doctor", "--json"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["schema"], "optpilot.diagnostics.v1")
        self.assertTrue(report["ok"])
        optional = [item for item in report["checks"] if item["name"] in {"docker", "harbor", "ssh"}]
        self.assertEqual(len(optional), 3)
        self.assertTrue(all(item["status"] == "info" and not item["available"] for item in optional))
        self.assertNotIn("diagnostic-test-secret", output.getvalue())
        self.assertFalse(list(self.root.iterdir()))

    def test_project_manifest_is_not_parsed_or_executed_and_missing_manifest_fails(self):
        self.assertFalse(diagnostics.inspect(self.root)["ok"])
        (self.root / "optpilot.experiment.yaml").write_text("!!python/object/apply:os.system ['false']")
        before = list(self.root.iterdir())
        self.assertTrue(diagnostics.inspect(self.root)["ok"])
        self.assertEqual(list(self.root.iterdir()), before)

    def test_cli_checks_initialized_definition_project_from_its_root(self):
        project = initialize(self.root / "definitions project")
        ledger = project / ".optpilot" / "experiments" / "experiments.sqlite3"
        before = ledger.read_bytes()
        output = StringIO()
        with patch("optpilot.cli.Path.cwd", return_value=project), redirect_stdout(output):
            self.assertEqual(main(["doctor", "--project", str(project), "--json"]), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["project-definition"]["status"], "ok")
        self.assertEqual(checks[EXPERIMENT_SCHEMA.name]["schemaVersion"], EXPERIMENT_SCHEMA.version)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertFalse(list(ledger.parent.glob("*.backup-*")))

        ledger.unlink()
        checks = {check["name"]: check for check in diagnostics.inspect(project)["checks"]}
        self.assertEqual(checks[EXPERIMENT_SCHEMA.name]["status"], "error")
        self.assertFalse(ledger.exists())

    def test_legacy_database_warns_without_migration_or_backup(self):
        path = self.root / "legacy.sqlite3"
        fixture = Path(__file__).resolve().parents[1] / "fixtures/active-databases-v0.2/experiments.sql"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(fixture.read_text())
        before = path.read_bytes()
        check = diagnostics.database_check(path, EXPERIMENT_SCHEMA)
        self.assertEqual(check["status"], "warning")
        self.assertEqual(check["schemaVersion"], 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [path])
        path.unlink()  # Windows also requires the diagnostic connection to be closed.

    def test_current_corrupt_and_future_databases_have_distinct_results(self):
        path = self.root / "store.sqlite3"
        with closing(open_database(path, EXPERIMENT_SCHEMA)):
            pass
        self.assertEqual(diagnostics.database_check(path, EXPERIMENT_SCHEMA)["status"], "ok")
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version=999")
        before = path.read_bytes()
        check = diagnostics.database_check(path, EXPERIMENT_SCHEMA)
        self.assertEqual(check["status"], "error")
        self.assertIn("newer", check["message"])
        self.assertEqual(path.read_bytes(), before)
        path.unlink()
        path.write_bytes(b"not sqlite")
        self.assertEqual(diagnostics.database_check(path, EXPERIMENT_SCHEMA)["status"], "error")

    def test_service_probes_require_explicit_selection_and_do_not_disclose_raw_output(self):
        private = b"private-host /private/home token=do-not-export"
        with patch("optpilot._worker_process.run_process") as run, patch.object(diagnostics, "probe_ssh") as ssh:
            diagnostics.inspect()
            run.assert_not_called()
            ssh.assert_not_called()
            with patch.object(diagnostics.shutil, "which", return_value="/private/tool/docker"):
                run.return_value = SimpleNamespace(returncode=0, stdout=private, stderr=private)
                report = diagnostics.inspect(docker=True)
                self.assertEqual(report["requestedServiceProbes"], ["docker"])
                self.assertEqual(report["checks"][-1]["code"], "ready")
                self.assertNotIn("private", json.dumps(report))
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
                self.assertEqual(run.call_args.kwargs["stdout_limit"], 4096)
                run.side_effect = TimeoutError(private.decode())
                report = diagnostics.inspect(docker=True)
                self.assertFalse(report["ok"])
                self.assertEqual(report["checks"][-1]["code"], "timeout")
                self.assertNotIn("do-not-export", json.dumps(report))

    def test_ssh_probe_reads_legacy_target_without_upgrading_and_omits_connection_details(self):
        registry = self.root / "resources"
        registry.mkdir()
        path = registry / "ssh-targets.sqlite3"
        fixture = Path(__file__).resolve().parents[1] / "fixtures/active-databases-v0.2/ssh-targets.sql"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(fixture.read_text())
            db.execute("INSERT INTO targets(id,name,host,python) VALUES (?,?,?,?)",
                       ("private-target", "Private name", "private-host", "python3"))
            db.commit()
        before = path.read_bytes()
        with patch("optpilot.experiment_ssh._invoke", return_value={"state": "ready"}) as invoke:
            result = diagnostics.probe_ssh("private-target")
            self.assertEqual(result["code"], "ready")
            self.assertEqual(invoke.call_args.args[1], "probe")
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(registry.iterdir()), [path])
            invoke.side_effect = OSError("secret-token and /private/home/ssh-key")
            result = diagnostics.probe_ssh("private-target")
            self.assertEqual(result["code"], "unavailable")
            self.assertNotIn("secret-token", json.dumps(result))
        path.unlink()

    def test_missing_ssh_registry_is_not_created_and_private_database_errors_are_hidden(self):
        self.assertEqual(diagnostics.probe_ssh("missing")["code"], "unavailable")
        self.assertFalse((self.root / "resources").exists())
        path = self.root / "database.sqlite3"
        path.touch()
        with patch.object(diagnostics.sqlite3, "connect", side_effect=sqlite3.DatabaseError("private path /secret.db")):
            check = diagnostics.database_check(path, EXPERIMENT_SCHEMA)
        self.assertEqual(check["status"], "error")
        self.assertNotIn("secret.db", json.dumps(check))

    def test_cli_service_probe_selection_is_explicit_in_reviewable_json(self):
        with patch.object(diagnostics, "probe_docker", return_value={"name": "docker-service", "status": "ok", "message": "ready"}), \
             patch.object(diagnostics, "probe_ssh", return_value={"name": "ssh-service", "status": "ok", "message": "ready"}) as ssh:
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["doctor", "--probe-docker", "--probe-ssh", "target", "--json"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["requestedServiceProbes"], ["docker", "ssh"])
            ssh.assert_called_once_with("target")


if __name__ == "__main__":
    unittest.main()
