"""A report must not invent pairing coordinates or expose unvalidated receipt fields."""

import copy
import hashlib
import json
from pathlib import Path
import unittest

from optpilot._comparison_analysis import matched_comparisons, runtime_summary
from optpilot._runtime_receipt import capture


def identity(receipt):
    content = {key: value for key, value in receipt.items() if key != "id"}
    receipt["id"] = "runtime:sha256:" + hashlib.sha256(json.dumps(
        content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return receipt


def trial(candidate, instance="case", *, score=1, seed=42, repetition=1, state="succeeded"):
    return {"candidateVersionId": candidate, "taskVersionId": "task", "instanceVersionId": instance,
            "metrics": {"score": score} if score is not None else {}, "state": state,
            "seed": seed, "repetition": repetition}


class ComparisonAnalysisTest(unittest.TestCase):
    def test_finite_scores_with_an_unrepresentable_delta_remain_valid_json(self):
        report = matched_comparisons({"candidateVersionIds": ["baseline", "candidate"],
                                      "trials": [trial("baseline", score=-1e308), trial("candidate", score=1e308)]})
        row, = report["comparisons"]
        self.assertEqual(row["matchedCases"], 1)
        self.assertEqual(row["deltaUnavailable"], "outside-finite-range")
        json.dumps(report, allow_nan=False)

    def test_pairing_uses_only_explicit_matching_coordinates_and_excludes_duplicates(self):
        trials = [trial("baseline", score=0), trial("candidate", score=2),
                  trial("baseline", "missing-score", score=0), trial("candidate", "missing-score", score=None),
                  trial("baseline", "unshared-seed", score=4), trial("candidate", "unshared-seed", seed=7),
                  trial("baseline", "ambiguous", score=0), trial("baseline", "ambiguous", score=4),
                  trial("candidate", "ambiguous", score=3),
                  trial("candidate", "failed", score=999, state="failed")]
        imported = trial("candidate", "unknown")
        imported.pop("seed")
        trials.append(imported)
        report = matched_comparisons({"candidateVersionIds": ["baseline", "candidate"], "trials": trials})
        row, = report["comparisons"]
        self.assertEqual(row["matchedCases"], 1)
        self.assertEqual(row["meanDelta"], 2)
        self.assertEqual(row["baselineScoredCases"], 3)
        self.assertEqual(row["candidateScoredCases"], 3)
        self.assertEqual(row["ambiguousCoordinates"], 1)
        self.assertEqual(report["scoredTrialsWithoutPairingCoordinates"], 1)

    def test_receipts_group_equivalent_environments_and_report_missing_records(self):
        first = capture(origin="local-python", core_version="test", role="evaluate", worker_path=Path(__file__))
        second = copy.deepcopy(first)
        second.update(capturedAt="2099-01-01T00:00:00.000+00:00", role="generate")
        identity(second)
        report = runtime_summary({"trials": [{"attempts": [{"runtimeReceipt": first}, {}]}],
                                  "generations": [{"runtimeReceipt": second}]})
        group, = report["environments"]
        self.assertEqual((group["attempts"], group["generations"]), (1, 1))
        self.assertEqual(report["attemptsWithoutReceipt"], 1)
        self.assertEqual(group["lastObservedAt"], second["capturedAt"])

    def test_correctly_rehashed_but_nonallowlisted_receipts_cannot_leak_into_public_summary(self):
        receipt = capture(origin="local-python", core_version="test", role="evaluate", worker_path=Path(__file__))
        receipt["environment"]["secret"] = "must-not-leak"
        identity(receipt)
        report = runtime_summary({"trials": [{"attempts": [{"runtimeReceipt": receipt}]}], "generations": []})
        self.assertEqual(report["environments"], [])
        self.assertEqual(report["invalidReceipts"], 1)
        self.assertNotIn("must-not-leak", json.dumps(report))

    def test_runtime_summary_is_bounded_and_discloses_omission(self):
        first = capture(origin="local-python", core_version="test", role="evaluate", worker_path=Path(__file__))
        second = copy.deepcopy(first)
        second["python"]["version"] = "3.11.0"
        identity(second)
        report = runtime_summary({"trials": [{"attempts": [{"runtimeReceipt": first}, {"runtimeReceipt": second}]}],
                                  "generations": []}, max_environments=1)
        self.assertEqual(len(report["environments"]), 1)
        self.assertEqual(report["attemptsWithReceipt"], 2)
        self.assertEqual(report["omittedEnvironmentRecords"], 1)


if __name__ == "__main__":
    unittest.main()
