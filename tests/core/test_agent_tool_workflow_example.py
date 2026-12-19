"""Exercise tool behavior and the catalog example's frozen run through Core."""

from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
import tempfile
import unittest

from catalog.agent_tool_workflow.toolkit import Tools, rows


ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "catalog" / "agent_tool_workflow"


class AgentToolWorkflowTests(unittest.TestCase):
    def test_combined_and_separate_tools_handle_empty_and_unknown_accounts(self):
        with closing(Tools(rows())) as tools:
            account = tools.resolve("blue-team")
            self.assertEqual(account, "blue")
            self.assertEqual(tools.resolve("operator's team"), None)
            for start, end, count, units in (("2026-07-01", "2026-07-02", 2, 235),
                                             ("2026-07-07", "2026-07-09", 0, 0)):
                expected = {"account": "blue", "rows": count, "units": units}
                self.assertEqual(tools.aggregate(account, start, end), expected)
                self.assertEqual(tools.combined("blue-team", start, end), expected)
            self.assertIsNone(tools.combined("unknown", "2026-07-01", "2026-07-02"))

    def test_definition_v1_project_registers_the_same_candidates_and_instances(self):
        from optpilot.definition_store import read_definition

        with tempfile.TemporaryDirectory(prefix="optpilot-agent-workflow-registration.") as tmp:
            root = Path(tmp) / "project"
            result = subprocess.run(
                [sys.executable, str(PROJECT / "run_definition.py"), str(root), "--image", "sha256:" + "7" * 64,
                 "--docker", str(Path(tmp) / "unavailable-docker"), "--register-only"],
                check=True, capture_output=True, text=True, timeout=30,
            )
            selected = json.loads((root / "versions.json").read_bytes())
            store = root / ".optpilot" / "experiments"
            self.assertEqual(json.loads(result.stdout), {
                "registered": True, "project": str(root.resolve()), "evaluation": selected["evaluation"],
            })
            self.assertTrue((root / ".optpilot" / "definition-v1").is_file())
            self.assertFalse((root / "optpilot.recording.json").exists())
            self.assertFalse((root / "deployment-review.json").exists())
            self.assertEqual(len(selected["candidates"]), 5)
            self.assertEqual(set(selected["instances"]), {"steady", "burst", "faults"})
            fixed = read_definition(store, selected["evaluation"])["document"]["spec"]
            self.assertEqual(fixed["environments"], {"reporting": selected["environment"]})
            self.assertEqual(fixed["participants"], selected["candidates"])
            self.assertTrue(all(row["instances"] == fixed["instances"] for row in fixed["assignments"]))
            self.assertEqual(set(fixed["instances"]), set(selected["instances"].values()))
            task = read_definition(store, selected["task"])["document"]["spec"]
            self.assertEqual(task["environment_interface"], selected["interface"])
            self.assertEqual(task["decisions"]["workflow_settings"]["operations"], ["evaluate_workload"])

    def test_reviews_freeze_tool_sources_and_reports_link_real_calls(self):
        with tempfile.TemporaryDirectory(prefix="optpilot-agent-workflow-test.") as tmp:
            root = Path(tmp)
            project = root / "project"
            copytree(PROJECT, project)
            env = {
                **os.environ,
                "OPTPILOT_DATA_DIR": str(root / "data"),
                "OPTPILOT_RESOURCE_STORE": str(root / "resources"),
            }
            store = str(root / "records")

            def command(*args):
                result = subprocess.run(
                    [sys.executable, "-m", "optpilot", "experiment", *args, "--store", store],
                    capture_output=True, check=True, text=True, env=env, cwd=root, timeout=30,
                )
                return json.loads(result.stdout)

            review = command("review", "--project", str(project), "--study", "compare-workflows")
            self.assertEqual(review["plannedTrials"], 15)
            # An edit to the file in the working tree must not change the frozen
            # tool results. Keep the original fixture's 120 + 115 + 230 + 245 + 190.
            (project / "usage.csv").write_text("account,day,units\nblue,2026-07-01,1\n", encoding="utf-8")
            run = command("run", "--project", str(project), "--review", review["id"], "--run-id", "audit")
            self.assertEqual(run["state"], "succeeded")
            self.assertEqual(run["reviewId"], review["id"])
            self.assertEqual(len(run["trials"]), 15)
            self.assertEqual({item["candidateVersionId"] for item in run["trials"]}, set(review["candidateVersionIds"]))
            self.assertEqual({item["instanceVersionId"] for item in run["trials"]}, set(review["instanceVersionIds"]))
            trials = {}
            for trial in run["trials"]:
                self.assertEqual(trial["state"], "succeeded")
                evidence = trial["evidence"]
                config = evidence["candidate"]
                trials[evidence["case"], config["workflow"], config["priority"], config["retry_limit"]] = trial["metrics"]
                self.assertEqual(len(evidence["requests"]), 8)
                self.assertEqual(len(evidence["outcomes"]), 8)
                report = evidence["outcomes"][0]
                if report["valid"]:
                    self.assertEqual(report["result"], {"account": "blue", "rows": 5, "units": 900})
                calls = evidence["calls"]
                self.assertEqual(len(calls), trial["metrics"]["tool_attempts"])
                self.assertEqual(len({(row["id"], row["tool"], row["attempt"]) for row in calls}), len(calls))
                self.assertEqual(Counter(row["tool"] for row in calls if row["outcome"] == "success"),
                                 evidence["tool_executions"])
                for tick in range(max(row["finish"] for row in calls)):
                    active = Counter(row["tool"] for row in calls if row["start"] <= tick < row["finish"])
                    self.assertLessEqual(sum(active.values()), evidence["active_limit"])
                    for tool, usage in active.items():
                        self.assertLessEqual(usage, evidence["pool_limits"][tool])

            failed = trials["faults", "separate", "deadline", 0]
            recovered = trials["faults", "separate", "deadline", 1]
            self.assertEqual((failed["valid_results"], recovered["valid_results"]), (6, 8))
            self.assertEqual(recovered["tool_attempts"] - failed["tool_attempts"], 2)
            self.assertEqual(recovered["retries"], 2)

            output = root / "report.json"
            command("report", "audit", "--output", str(output), "--include-evidence")
            report = json.loads(output.read_bytes())
            self.assertTrue(report["includesEvidence"])
            self.assertEqual(report["run"]["id"], run["id"])
            self.assertEqual(report["observedVersionIds"], run["usedVersionIds"])


if __name__ == "__main__":
    unittest.main()
