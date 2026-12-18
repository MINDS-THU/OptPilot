"""Static launch checks and history for an exact Evaluation version."""

from copy import deepcopy
import sqlite3
import unittest
from unittest.mock import patch

import test_batch_support as fixture
from optpilot._experiment_store import database, read_database, transaction
from optpilot.definition_store import validate_runtime_settings
from optpilot.evaluation_ledger import allocate_evaluation
from optpilot.evaluation_preflight import preflight_evaluation
from optpilot.evaluation_queries import evaluation_page


class EvaluationPreflightTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.BatchSupportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.runtime = self.fixture.runtime
        self.document = self.fixture.evaluation
        self.ref = self.fixture.save(self.document)

    def check(self, *, profile="batch", environment=None, runtime=None, evaluation_ref=None):
        return preflight_evaluation(
            self.store, evaluation_ref or self.ref, self.runtime if runtime is None else runtime,
            profile=profile, environment=environment,
        )

    def test_both_baseline_profiles_use_fixed_links_without_provider_or_allocation(self):
        path = self.store / "experiments.sqlite3"
        before = path.read_bytes()
        original_inputs = deepcopy(self.runtime)
        with (
            patch("subprocess.Popen", side_effect=AssertionError("unexpected provider process")),
            patch("socket.create_connection", side_effect=AssertionError("unexpected contact")),
        ):
            for profile in ("batch", "interaction"):
                result = self.check(profile=profile, environment="")
                self.assertEqual(result, {"validation": {"valid": True, "errors": []},
                                          "support": {"valid": True, "errors": []}})
        self.assertEqual(evaluation_page(self.store, evaluation_version=self.ref)["evaluations"], [])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.runtime, original_inputs)

    def test_invalid_runtime_does_not_produce_a_profile_result(self):
        for runtime, path in (([], "$.runtime"), ({**self.runtime, "kind": "Evaluation"}, "$.runtime"),
                              ({**self.runtime, "spec": {"backends": {}, "participants": {"unknown": {}}}},
                               "$.runtime.spec.participants.unknown")):
            with self.subTest(runtime=runtime):
                result = self.check(runtime=runtime)
                self.assertEqual(result["validation"], validate_runtime_settings(self.store, runtime, self.ref).to_dict())
                self.assertFalse(result["validation"]["valid"])
                self.assertTrue(any(issue["path"].startswith(path) for issue in result["validation"]["errors"]))
                self.assertIsNone(result["support"])

    def test_profile_scope_reports_environment_and_budget_for_valid_runtime(self):
        document = deepcopy(self.document)
        document["spec"]["environments"]["shared"] = self.fixture.f.fixture.environment
        document["spec"]["budget"]["limits"] = [{"meter": "docker_execution_count", "limit": 1, "enforcement": "hard"}]
        ref = self.fixture.save(document)
        for environment, expected in ((None, "ambiguous"), ("absent", "not declared"), ("shared", "mode=create")):
            with self.subTest(environment=environment):
                result = self.check(evaluation_ref=ref, environment=environment)
                self.assertTrue(result["validation"]["valid"])
                self.assertFalse(result["support"]["valid"])
                self.assertTrue(any(expected in issue["message"] for issue in result["support"]["errors"]))
                self.assertTrue(any(issue["path"] == "$.evaluation.spec.budget.limits[0]"
                                    for issue in result["support"]["errors"]))
        result = self.check(evaluation_ref=ref, environment="")
        self.assertEqual([issue["path"] for issue in result["support"]["errors"]], ["$.evaluation.spec.budget.limits[0]"])
        result = self.check(profile="unregistered", environment="")
        self.assertEqual(result["support"]["errors"][0]["path"], "$.profile")

    def test_profile_does_not_infer_generator_provider_from_config(self):
        document = deepcopy(self.document)
        program = self.fixture.f.fixture.program
        generator = self.fixture.save({"$schema": self.runtime["$schema"], "kind": "CandidateGenerator",
                                       "spec": {"program": program, "options": None}})
        document["spec"]["participants"] = {"participant": generator}
        document["spec"]["trials"] = {"participant": {"instances": [self.fixture.f.instance],
                                                        "feedback": self.fixture.f.function,
                                                        "feedback_schema": True}}
        runtime = {**self.runtime, "spec": {"backends": {"b": {"adapter": program, "config": None, "credentials": {}}},
                                            "participants": {"participant": {"generator": "b"}}}}
        result = self.check(profile="interaction", evaluation_ref=self.fixture.save(document), runtime=runtime)
        self.assertTrue(result["validation"]["valid"])
        self.assertFalse(result["support"]["valid"])
        self.assertTrue(any("provider" in issue["message"] for issue in result["support"]["errors"]))

    def test_exact_system_stop_passes_only_interaction_preflight(self):
        task = deepcopy(self.fixture.f.task_doc)
        task["spec"]["stop"] = {"sources": {}, "compute": self.fixture.f.function,
            "schedule": {"every": {"clock": "system", "seconds": 1}}}
        self.fixture.replace_task(task, binding={"kind": "program", "decisions": ["choose"],
            "program": self.fixture.f.fixture.program, "options": None})
        reference = self.fixture.save(self.fixture.evaluation)
        program = self.fixture.f.fixture.program
        runtime = {"$schema": self.runtime["$schema"], "kind": "RuntimeSettings",
            "spec": {"backends": {"b": {"adapter": program, "config": None, "credentials": {}}},
                     "participants": {"participant": {"candidate": "b"}}}}
        interaction = self.check(profile="interaction", evaluation_ref=reference, environment="", runtime=runtime)
        self.assertTrue(interaction["validation"]["valid"], interaction)
        self.assertTrue(interaction["support"]["valid"], interaction)
        batch = self.check(profile="batch", evaluation_ref=reference, environment="", runtime=runtime)
        self.assertFalse(batch["support"]["valid"])
        self.assertTrue(any("Task.stop" in issue["message"] for issue in batch["support"]["errors"]))

    def test_exact_evaluation_lookup_cannot_use_another_kind_or_missing_store(self):
        for ref in (self.fixture.f.instance, "v-" + "0" * 64, "an-artifact-id"):
            with self.subTest(ref=ref):
                result = self.check(evaluation_ref=ref)
                self.assertFalse(result["validation"]["valid"])
                self.assertTrue(result["validation"]["errors"][0]["path"].startswith("$.evaluation"))
                self.assertIsNone(result["support"])
                with self.assertRaises(ValueError):
                    evaluation_page(self.store, evaluation_version=ref)
        absent = self.store.parent / "missing-store"
        result = preflight_evaluation(absent, self.ref, self.runtime, profile="batch")
        self.assertEqual(result["validation"]["errors"][0]["path"], "$.evaluation")
        self.assertIsNone(result["support"])
        self.assertFalse(validate_runtime_settings(absent, self.runtime, self.ref).valid)
        with self.assertRaises(FileNotFoundError):
            evaluation_page(absent, evaluation_version=self.ref)
        self.assertFalse(absent.exists())

    def test_version_filter_scopes_watermark_results_and_cursor_without_runtime_payload(self):
        second = self.fixture.save(self.document)
        for run_id, ref in (("one", self.ref), ("foreign", second), ("two", self.ref)):
            allocate_evaluation(self.store, ref, self.runtime, run_id=run_id)
        first = evaluation_page(self.store, evaluation_version=self.ref, limit=1)
        self.assertEqual([item["id"] for item in first["evaluations"]], ["two"])
        cursor = first["next_cursor"]
        allocate_evaluation(self.store, self.ref, self.runtime, run_id="new")
        rest = evaluation_page(self.store, evaluation_version=self.ref, cursor=cursor)
        self.assertEqual([item["id"] for item in rest["evaluations"]], ["one"])
        self.assertTrue(all(item["evaluation_version"] == self.ref for item in first["evaluations"] + rest["evaluations"]))
        self.assertFalse(any("runtime" in key or "resolution" in key for key in rest["evaluations"][0]))
        for other_version in (None, second):
            with self.subTest(other_version=other_version), self.assertRaisesRegex(ValueError, "Invalid cursor"):
                evaluation_page(self.store, evaluation_version=other_version, cursor=cursor)
        global_cursor = evaluation_page(self.store, limit=1)["next_cursor"]
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            evaluation_page(self.store, evaluation_version=self.ref, cursor=global_cursor)
        self.assertEqual([item["id"] for item in evaluation_page(self.store, evaluation_version=second)["evaluations"]],
                         ["foreign"])

    def test_content_integrity_is_rechecked_and_read_connection_blocks_writes(self):
        with read_database(self.store) as db, self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            db.execute("UPDATE versions SET revision=revision")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE versions SET spec=json_set(spec,'$.name','changed') WHERE id=?", (self.ref,))
        with self.assertRaisesRegex(ValueError, "content integrity"):
            evaluation_page(self.store, evaluation_version=self.ref)
        result = self.check()
        self.assertIn("content integrity", result["validation"]["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
