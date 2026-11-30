"""Reconstruct editable selections from complete frozen reviews, not graph cards."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import experiment
from optpilot._experiment_store import database, encode


class RunSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        self.store = Path(temporary.name) / "records"
        (self.root / "grade.py").write_text("def evaluate(value, context): return {'score':value['x']}\n")
        (self.root / "search.py").write_text("def propose(context): return {'x':2}\n")
        self.data = {
            "tasks": [
                {
                    "id": "task",
                    "evaluator": "grade.py:evaluate",
                    "decisionContract": {"format": "parameters", "schema": {"x": {"valueType": "int"}}},
                    "metrics": [{"name": "score", "direction": "minimize"}],
                }
            ],
            "instances": [
                {"id": f"case-{i}", "task": "task", "private": {"hidden": "do not return"}}
                for i in range(400)
            ],
            "suites": [
                {"id": "suite", "instances": ["case-0", "case-1"]},
                {"id": "overlap", "instances": ["case-1", "case-2"]},
            ],
            "candidates": [{"id": "baseline", "format": "parameters", "value": {"x": 1}}],
            "generators": [{"id": "generator", "entrypoint": "search.py:propose"}],
        }
        self.write()

    def write(self):
        (self.root / "optpilot.experiment.yaml").write_text(json.dumps(self.data))

    def save_run(self, selection):
        review = experiment.review(self.root, self.store, selection)
        experiment.admit(self.store, review["id"], "saved-run")
        return review

    def test_graph_clipping_does_not_lose_any_of_400_reviewed_instances(self):
        review = self.save_run(
            {"instanceIds": [row["id"] for row in self.data["instances"]], "candidateIds": ["baseline"]}
        )
        graph = experiment.graph_page(self.store, max_versions=300)
        self.assertTrue(graph["runs"][0]["projectionTruncated"])
        self.assertLess(len(graph["runs"][0]["instanceVersionIds"]), 400)
        with patch(
            "optpilot._experiment_queries.get_trials", side_effect=AssertionError("Do not load trials")
        ):
            selection = experiment.selection_for_run(self.store, "saved-run")
        self.assertEqual(selection["instanceIds"], review["instanceVersionIds"])
        self.assertEqual(len(selection["instanceIds"]), 400)
        self.assertEqual(experiment.review(self.root, self.store, selection), review)
        self.assertNotIn("hidden", json.dumps(selection))

    def test_suites_generator_baseline_ssh_and_resource_budgets_survive_working_source_changes(self):
        review = self.save_run(
            {
                "title": "Pinned selection",
                "suiteIds": ["suite", "overlap"],
                "instanceIds": ["case-1", "case-3"],
                "candidateIds": ["baseline"],
                "generatorId": "generator",
                "generationBudget": 4,
                "repetitions": 3,
                "seed": 123,
                "retries": 2,
                "timeoutSeconds": 19,
                "metric": "score",
                "direction": "minimize",
                "sshTarget": "lab-worker",
                "resourceBudgets": [{"capability": "gpu-time", "unit": "seconds", "limit": 12.5}],
            }
        )
        self.data["suites"][0]["instances"] = ["case-399"]
        self.data["candidates"][0]["value"] = {"x": 99}
        self.write()
        (self.root / "search.py").write_text("raise RuntimeError('new unsaved generator')\n")
        selection = experiment.selection_for_run(self.store, "saved-run")
        self.assertEqual(selection["suiteIds"], review["suiteVersionIds"])
        self.assertEqual(selection["candidateIds"], review["candidateVersionIds"])
        self.assertEqual(selection["generatorId"], review["generatorVersionId"])
        self.assertEqual(selection["instanceIds"], review["instanceVersionIds"][:2])
        for name in (
            "title",
            "generationBudget",
            "repetitions",
            "seed",
            "retries",
            "timeoutSeconds",
            "metric",
            "direction",
            "sshTarget",
            "resourceBudgets",
        ):
            self.assertEqual(selection[name], review[name])
        self.assertEqual(experiment.review(self.root, self.store, selection), review)
        self.root.rename(self.root.with_name("moved-project"))
        self.assertEqual(experiment.selection_for_run(self.store, "saved-run"), selection)

    def test_suite_only_selection_does_not_pin_every_member_again(self):
        review = self.save_run({"suiteIds": ["suite", "overlap"], "candidateIds": ["baseline"]})
        selection = experiment.selection_for_run(self.store, "saved-run")
        self.assertEqual(selection["instanceIds"], [])
        self.assertEqual(selection["suiteIds"], review["suiteVersionIds"])
        self.assertNotIn("generationBudget", selection)
        self.assertNotIn("generatorId", selection)
        self.assertEqual(experiment.review(self.root, self.store, selection), review)

    def test_missing_or_inconsistent_review_is_rejected_without_default_selection(self):
        review = self.save_run({"suiteIds": ["suite"], "candidateIds": ["baseline"]})
        with self.assertRaisesRegex(ValueError, "Unknown experiment run"):
            experiment.selection_for_run(self.store, "missing")
        with database(self.store) as db:
            malformed = dict(review, instanceVersionIds=review["instanceVersionIds"][:1])
            db.execute("UPDATE reviews SET spec=? WHERE id=?", (encode(malformed), review["id"]))
            db.commit()
        with self.assertRaisesRegex(ValueError, "no valid frozen review selection"):
            experiment.selection_for_run(self.store, "saved-run")
        with database(self.store) as db:
            # Simulate external damage; normal foreign keys prevent this loss.
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM reviews WHERE id=?", (review["id"],))
            db.commit()
        with self.assertRaisesRegex(ValueError, "no valid frozen review selection"):
            experiment.selection_for_run(self.store, "saved-run")

    def test_generated_candidates_are_not_promoted_to_fixed_baselines(self):
        review = self.save_run(
            {
                "instanceIds": ["case-0"],
                "candidateIds": ["baseline"],
                "generatorId": "generator",
                "generationBudget": 1,
            }
        )
        with patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.store.parent / "resources")}):
            run = experiment.execute(self.store, review["id"], "saved-run")
        self.assertEqual(run["state"], "succeeded", run.get("error"))
        self.assertEqual(len(run["generations"]), 1)
        generated = run["generations"][0]["candidateVersionIds"][0]
        selection = experiment.selection_for_run(self.store, "saved-run")
        self.assertEqual(selection["candidateIds"], review["candidateVersionIds"])
        self.assertNotIn(generated, selection["candidateIds"])
        self.assertEqual(experiment.review(self.root, self.store, selection), review)

    def test_run_and_review_are_read_from_one_snapshot(self):
        from optpilot import _experiment_queries as queries

        review = self.save_run({"instanceIds": ["case-0"], "candidateIds": ["baseline"]})
        original_get_run = queries.get_run

        def concurrent_write(db, run_id):
            row = original_get_run(db, run_id)
            with database(self.store) as writer:
                writer.execute("UPDATE reviews SET spec=? WHERE id=?", ("{}", review["id"]))
                writer.commit()
            return row

        with patch.object(queries, "get_run", side_effect=concurrent_write):
            selection = experiment.selection_for_run(self.store, "saved-run")
        self.assertEqual(selection["title"], review["title"])
        with self.assertRaisesRegex(ValueError, "no valid frozen review selection"):
            experiment.selection_for_run(self.store, "saved-run")


if __name__ == "__main__":
    unittest.main()
