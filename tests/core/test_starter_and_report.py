"""A fresh wheel user can run, inspect and share an offline comparison."""

from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
import shlex
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import experiment
from optpilot.cli import main
from optpilot.comparison_report import comparison, export, html_report
from optpilot.starter import initialize, demo


class StarterTests(unittest.TestCase):
    def test_demo_runs_and_preserves_history_when_a_candidate_changes(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temp) / "resources")}):
            project = Path(temp) / "first run"
            _, first = demo(project)
            self.assertEqual(first["state"], "succeeded")
            self.assertEqual(first["completedTrials"], 10)
            original_id = first["candidateVersionIds"][0]
            candidate = project / "word_count.py"
            candidate.write_text(candidate.read_text() + "\n# A subsequent source version\n")
            _, second = demo(project)
            self.assertEqual(second["state"], "succeeded")
            self.assertNotEqual(first["id"], second["id"])
            self.assertNotEqual(original_id, second["candidateVersionIds"][0])
            retained = experiment.detail(project / ".optpilot/experiments", first["id"])
            self.assertEqual(retained["candidateVersionIds"], first["candidateVersionIds"])
            self.assertEqual(retained["aggregates"], first["aggregates"])

    def test_init_refuses_nonempty_destination_and_keeps_existing_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "notes.txt").write_text("user content")
            with self.assertRaisesRegex(ValueError, "not empty"):
                initialize(root)
            self.assertEqual(list(root.iterdir()), [root / "notes.txt"])
            self.assertEqual((root / "notes.txt").read_text(), "user content")

    @unittest.skipIf(os.name == "nt", "Creating symlinks needs Windows developer privileges")
    def test_init_refuses_symlink_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "real").mkdir()
            (root / "link").symlink_to(root / "real", target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                initialize(root / "link")
            self.assertEqual(list((root / "real").iterdir()), [])

    def test_cli_init_then_json_demo_and_report(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temp) / "resources")}):
            project = Path(temp) / "project"
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["init", str(project)]), 0)
            self.assertTrue((project / ".optpilot" / "definition-v1").is_file())
            self.assertFalse((project / "optpilot.experiment.yaml").exists())
            from optpilot.definition_store import definition_graph_page
            self.assertEqual(definition_graph_page(project / ".optpilot" / "experiments")["definitions"], [])
            project = Path(temp) / "demo"
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["demo", str(project), "--json"]), 0)
            result = json.loads(output.getvalue())
            def query(*args):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["experiment", *args, "--project", str(project)]), 0)
                return json.loads(output.getvalue())
            self.assertEqual(query("summary", result["id"])["completedTrials"], 10)
            first = query("trials", result["id"], "--limit", "2", "--state", "succeeded")
            second = query("trials", result["id"], "--limit", "2", "--state", "succeeded",
                           "--cursor", first["nextCursor"])
            self.assertTrue(first["hasMore"])
            self.assertFalse({t["id"] for t in first["trials"]} & {t["id"] for t in second["trials"]})
            self.assertEqual(query("trials", result["id"], "--state", "failed")["trials"], [])
            selected = query("trial-evidence", result["id"], first["trials"][0]["id"])
            self.assertTrue(selected)
            self.assertEqual(query("generations", result["id"])["generations"], [])
            self.assertEqual(len(query("history", "--state", "succeeded")["runs"]), 1)
            self.assertTrue(query("versions", "--limit", "2")["hasMore"])
            report = Path(temp) / "report.html"
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["experiment", "report", "--project", str(project), result["id"], "--output", str(report)]), 0)
            self.assertIn("Compare document rankers", report.read_text())
            with redirect_stderr(StringIO()):
                self.assertEqual(main(["experiment", "report", "--project", str(project), result["id"], "--output", str(report)]), 1)

    def test_cli_demo_prints_summary_and_commands_for_a_project_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temp) / "resources")}
        ):
            project = (Path(temp) / "first experiment").absolute()
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["demo", str(project)]), 0)

            lines = output.getvalue().splitlines()
            self.assertIn("Compare document rankers: succeeded", lines)
            self.assertIn("Trials: 10 / 10", lines)
            run_id = next(line.removeprefix("Run: ") for line in lines if line.startswith("Run: "))
            store = project / ".optpilot" / "experiments"
            self.assertEqual(experiment.detail(store, run_id)["state"], "succeeded")
            project_arg = f'"{project}"' if os.name == "nt" else shlex.quote(str(project))
            self.assertIn(f"Evidence: optpilot experiment detail --project {project_arg} {run_id}", lines)
            self.assertIn(
                f"Report: optpilot experiment report --project {project_arg} {run_id} --output comparison.html",
                lines,
            )


class ComparisonReportTests(unittest.TestCase):
    def test_partial_and_summary_imports_separate_reviewed_settings_from_observed_evidence(self):
        from optpilot.external_results import import_report

        fixture = Path(__file__).resolve().parents[1] / "fixtures/harbor"
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temp) / "resources")}):
            store = Path(temp) / "records"
            catalog = experiment.discover(fixture, store)
            ids = {item["artifactId"]: item["id"] for item in catalog["versions"]}
            review = experiment.review(fixture, store, {"suiteIds": ["terminology"], "candidateIds": ["nop", "oracle"]})
            source = {"format": "optpilot.results.v1", "jobId": "partial", "source": "offline-test",
                      "state": "succeeded", "reportedTrials": 100, "summary": {"mean": 0.5},
                      "trials": [{"id": "one", "instance": "question", "candidate": "answer", "state": "succeeded"}]}
            imported = import_report(store, review["id"], source, {
                "candidates": {"answer": ids["nop"]}, "instances": {"question": ids["help-topic"]}})
            report = comparison(store, imported["runId"])
            self.assertEqual(report["externalCoverage"]["reportedTrials"], 100)
            self.assertEqual(report["externalCoverage"]["importedTrials"], 1)
            self.assertNotIn("seed", report["run"])
            self.assertIn("seed", report["reviewedConfiguration"])
            self.assertNotIn(ids["oracle"], report["observedVersionIds"])
            oracle = next(item for item in report["versions"] if item["id"] == ids["oracle"])
            self.assertEqual(oracle["scope"], "review-only")
            html = html_report(report)
            self.assertIn("1 of 100 reported trials imported", html)
            self.assertIn("0 / 1", html)
            task = next(item for item in report["versions"] if item["kind"] == "task")
            self.assertIn(task["name"], html)
            source.update(jobId="summary", trials=[])
            imported = import_report(store, review["id"], source, {"candidates": {}, "instances": {}})
            report = comparison(store, imported["runId"])
            self.assertEqual(report["aggregates"], [])
            self.assertEqual(report["observedVersionIds"], [])
            self.assertIn("no individual trial scores", html_report(report))

    def test_export_uses_saved_data_and_omits_raw_evidence_by_default(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temp) / "resources")}):
            root = Path(temp)
            project, result = demo(root / "project")
            store = project / ".optpilot/experiments"
            (project / "documents.json").write_text("changed after run")
            public = comparison(store, result["id"])
            self.assertFalse(public["includesEvidence"])
            self.assertNotIn("trials", public)
            self.assertEqual(public["aggregates"], result["aggregates"])
            self.assertTrue(any(item["files"] for item in public["versions"]))
            self.assertNotIn('"private"', json.dumps(public))
            private = comparison(store, result["id"], include_evidence=True)
            self.assertEqual(len(private["trials"]), 10)
            self.assertIn("evidence", private["trials"][0])
            output = root / "comparison.json"
            export(store, result["id"], output)
            self.assertEqual(json.loads(output.read_text()), public)

    def test_html_escapes_untrusted_titles_metrics_and_evidence(self):
        attack = '<script>alert("private")</script>'
        report = {"run": {"title": attack}, "versions": [], "trialStates": {"failed": 1},
                  "aggregates": [], "limitations": [attack], "includesEvidence": True, "trials": [{"evidence": attack}]}
        html = html_report(report)
        self.assertNotIn(attack, html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("No scored trials", html)


if __name__ == "__main__":
    unittest.main()
