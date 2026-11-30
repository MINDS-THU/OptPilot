"""Optional Optuna integration contracts, including real frozen worker execution."""

from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from optpilot import experiment
from optpilot.optuna_generator import propose

HAS_OPTUNA = importlib.util.find_spec("optuna") is not None
SOURCE = Path(__file__).resolve().parents[2] / "catalog" / "optuna_inventory"


def context():
    return {
        "seed": 42,
        "generatedCount": 0,
        "remainingBudget": 5,
        "feedback": [],
        "tasks": [
            {
                "decisionContract": {
                    "format": "parameters",
                    "schema": {
                        "x": {"valueType": "float", "min": -10, "max": 10},
                        "count": {"valueType": "int", "min": 1, "max": 5},
                        "mode": {"valueType": "categorical", "values": ["a", "b"]},
                        "enabled": {"valueType": "bool"},
                    },
                }
            }
        ],
    }


def observation(candidate, trial, score, instance="instance-a"):
    return {
        "trialId": trial,
        "candidateVersionId": candidate,
        "instanceVersionId": instance,
        "format": "parameters",
        "value": {"x": 0.0, "count": 2, "mode": "a", "enabled": False},
        "metrics": {"cost": score},
    }


class OptionalDependencyTest(unittest.TestCase):
    def test_absent_dependency_has_actionable_installation_error(self):
        with patch.dict(sys.modules, {"optuna": None}):
            with self.assertRaisesRegex(ImportError, r"optpilot\[optuna\]"):
                propose(context(), metric="cost", direction="minimize", observations_per_candidate=1)


@unittest.skipUnless(HAS_OPTUNA, "Install optpilot[optuna] to run optional integration contracts")
class OptunaGeneratorTest(unittest.TestCase):
    def setUp(self):
        import optuna

        self.optuna = optuna
        # Observe the real reconstructed study; sampling and trial validation
        # still run in Optuna rather than a fake optimizer.
        self.studies = []
        create = optuna.create_study

        def record(*args, **kwargs):
            study = create(*args, **kwargs)
            self.studies.append(study)
            return study

        self.patcher = patch.object(optuna, "create_study", side_effect=record)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def propose(self, data, count=2, **kwargs):
        return propose(data, metric="cost", direction="minimize", observations_per_candidate=count, **kwargs)

    def test_same_context_is_repeatable_and_changed_ordinal_advances_without_feedback(self):
        data = context()
        first = self.propose(data)
        self.assertEqual(first, self.propose(deepcopy(data)))
        data["generatedCount"] += 1
        self.assertNotEqual(first, self.propose(data))
        self.assertEqual(set(first), {"x", "count", "mode", "enabled"})
        self.assertIs(type(first["count"]), int)
        self.assertIs(type(first["enabled"]), bool)
        self.assertTrue(-10 <= first["x"] <= 10)

    def test_complete_versions_are_aggregated_separately_and_feedback_order_does_not_matter(self):
        data = context()
        data["feedback"] = [
            observation("a", "1", 0),
            observation("a", "2", 4, "instance-b"),
            observation("b", "3", 10),
            observation("b", "4", 20, "instance-b"),
        ]
        first = self.propose(data, n_startup_trials=0)
        complete = self.studies[-1].get_trials(states=(self.optuna.trial.TrialState.COMPLETE,))
        self.assertEqual([trial.value for trial in complete], [2.0, 15.0])
        self.assertEqual([trial.user_attrs["candidateVersionId"] for trial in complete], ["a", "b"])
        self.assertEqual(complete[0].params, complete[1].params)
        data["feedback"].reverse()
        self.assertEqual(first, self.propose(data, n_startup_trials=0))

    def test_partial_failed_unknown_nonfinite_and_out_of_space_candidates_are_not_penalties(self):
        data = context()
        data["feedback"] = [
            observation("complete-zero", "0", 0),
            observation("complete-zero", "1", 0),
            observation("partial", "2", -1000),
        ]
        for index, invalid in enumerate((None, float("nan"), float("inf"), True)):
            data["feedback"] += [
                observation(f"invalid-{index}", f"bad-{index}", invalid),
                observation(f"invalid-{index}", f"other-{index}", -1000),
            ]
        failed = observation("failed", "failure", -1000)
        failed["state"] = "failed"
        data["feedback"] += [failed, observation("failed", "failure-other", -1000)]
        outside = observation("outside", "outside-1", -1000)
        outside["value"]["x"] = 11
        data["feedback"] += [outside, dict(outside, trialId="outside-2")]
        self.propose(data)
        complete = self.studies[-1].get_trials(states=(self.optuna.trial.TrialState.COMPLETE,))
        self.assertEqual(
            [(trial.value, trial.user_attrs["candidateVersionId"]) for trial in complete],
            [(0, "complete-zero")],
        )

    def test_duplicate_trial_ids_and_different_case_coverage_are_rejected(self):
        data = context()
        data["feedback"] = [observation("a", "same", 0), observation("a", "same", 0)]
        with self.assertRaisesRegex(ValueError, "Duplicate feedback"):
            self.propose(data)
        data["feedback"] = [
            observation("a", "1", 1),
            observation("a", "2", 2),
            observation("b", "3", 1),
            observation("b", "4", 2, "different"),
        ]
        with self.assertRaisesRegex(ValueError, "different instance coverage"):
            self.propose(data)

    def test_large_finite_scores_preserve_cancellation_and_unrepresentable_inputs_are_omitted(self):
        data = context()
        data["feedback"] = [
            observation("finite", str(index), value) for index, value in enumerate((1e308, 1.0, -1e308))
        ]
        data["feedback"] += [
            observation("overflow", f"overflow-{index}", value)
            for index, value in enumerate((10**1000, 0, 0))
        ]
        self.propose(data, count=3)
        complete = self.studies[-1].get_trials(states=(self.optuna.trial.TrialState.COMPLETE,))
        self.assertEqual(len(complete), 1)
        self.assertEqual(complete[0].value, 1 / 3)

    def test_budget_and_unsupported_spaces_fail_explicitly(self):
        data = context()
        data["remainingBudget"] = 0
        self.assertEqual(self.propose(data), [])
        self.assertEqual(self.studies, [])
        for field, value in (("min", float("nan")), ("step", 2)):
            data = context()
            data["tasks"][0]["decisionContract"]["schema"]["x"][field] = value
            with self.assertRaises(ValueError):
                self.propose(data)
        data = context()
        data["tasks"] *= 2
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.propose(data)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.propose(context(), count=0)
        for task in (None, {"decisionContract": None}, {"decisionContract": []}):
            data = context()
            data["tasks"] = [task]
            with self.assertRaisesRegex(ValueError, "parameter decisions"):
                self.propose(data)

    def test_objective_direction_and_released_scores_reach_real_sampler(self):
        data = context()
        data["feedback"] = [observation("a", "1", -10), observation("b", "2", 10)]
        data["feedback"][0]["value"]["x"] = -8.0
        data["feedback"][1]["value"]["x"] = 8.0
        minimum = self.propose(data, count=1, n_startup_trials=0)
        maximum = propose(
            data, metric="cost", direction="maximize", observations_per_candidate=1, n_startup_trials=0
        )
        self.assertNotEqual(minimum, maximum)
        self.assertEqual(self.studies[-1].direction, self.optuna.study.StudyDirection.MAXIMIZE)

    def test_native_worker_freezes_proposals_and_releases_only_prior_allowed_training_feedback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project, store = root / "project", root / "records"
            shutil.copytree(SOURCE, project)
            with patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(root / "resources")}):
                review = experiment.review(
                    project,
                    store,
                    {
                        "suiteIds": ["training"],
                        "candidateIds": ["baseline"],
                        "generatorId": "optuna-tpe",
                        "generationBudget": 2,
                        "metric": "daily_cost",
                        "direction": "minimize",
                        "seed": 42,
                    },
                )
                training = experiment.execute(store, review["id"], "test-optuna-training")
                self.assertEqual(training["state"], "succeeded", training.get("error"))
                self.assertEqual(training["completedTrials"], 9)
                self.assertEqual(len(training["generations"]), 2)
                prior = set(review["candidateVersionIds"])
                for generation in training["generations"]:
                    feedback = generation["input"]["feedback"]
                    self.assertEqual({row["candidateVersionId"] for row in feedback}, prior)
                    self.assertEqual(len(feedback), len(prior) * 3)
                    self.assertTrue(all(set(row["metrics"]) == {"daily_cost"} for row in feedback))
                    self.assertNotIn("demand_seed", json.dumps(generation["input"]))
                    self.assertNotIn("evidence", generation["input"])
                    self.assertIn("optuna", generation["runtimeReceipt"]["dependencies"]["versions"])
                    prior.update(generation["candidateVersionIds"])
                chosen = training["generations"][-1]["candidateVersionIds"][0]
                before = experiment.version(store, chosen)
                # Compare the saved candidate itself, not a copy of its guessed
                # parameters and not a generator allowed to train on holdout.
                holdout_review = experiment.review(
                    project,
                    store,
                    {
                        "suiteIds": ["holdout"],
                        "candidateIds": [review["candidateVersionIds"][0], chosen],
                        "seed": 42,
                    },
                )
                holdout = experiment.execute(store, holdout_review["id"], "test-optuna-holdout")
                self.assertEqual(holdout["state"], "succeeded", holdout.get("error"))
                self.assertEqual(holdout["completedTrials"], 6)
                self.assertEqual(holdout["generations"], [])
                self.assertEqual(experiment.version(store, chosen), before)
                self.assertTrue(
                    set(review["instanceVersionIds"]).isdisjoint(holdout_review["instanceVersionIds"])
                )

    def test_documented_runner_selects_a_frozen_version_and_exports_complete_reports(self):
        spec = importlib.util.spec_from_file_location("inventory_demo", SOURCE / "run.py")
        demo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(demo)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results"
            with patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(Path(temporary) / "resources")}):
                result = demo.run(output)
                training = experiment.detail(output / "records", result["trainingRunId"])
                self.assertEqual(training["completedTrials"], 51)
                self.assertEqual(len(training["generations"]), 16)
                self.assertEqual(
                    experiment.version(output / "records", result["selectedVersionId"])["definition"][
                        "value"
                    ],
                    result["selectedParameters"],
                )
                self.assertEqual(json.loads((output / "summary.json").read_text()), result)
                for filename in ("training.html", "holdout.html"):
                    self.assertIn("<!doctype html>", (output / filename).read_text().lower())
                self.assertTrue(
                    all(row["validTrials"] == row["totalTrials"] == 3 for row in result["holdout"])
                )
                with self.assertRaises(FileExistsError):
                    demo.run(output)


if __name__ == "__main__":
    unittest.main()
