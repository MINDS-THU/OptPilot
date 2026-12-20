"""Fixed function provenance survives retries and failed calculation attempts."""

from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from unittest.mock import patch

import test_evaluation_ledger as ledger_fixture
from optpilot._evaluation_computations import (
    admit_computation, finish_computation, read_computation,
)
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_store import IdentityConflict, put_json, read_json
from optpilot._evaluation_store import get_run
from optpilot._experiment_store import database, transaction
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation


class ComputationLedgerTest(unittest.TestCase):
    def setUp(self):
        ledger_fixture.EvaluationLedgerTest.setUp(self)
        allocate_evaluation(self.store, self.version, self.runtime, run_id="run", at=1)
        admit_evaluation(self.store, "run", resolution={}, procedure_run_id="procedure", at=2)

    def admit(self, **changes):
        arguments = {"purpose": "permissions", "owner_version": self.version,
                     "function_pointer": "/spec/permissions", "cause_key": "permission-1",
                     "input": {"service": "read_artifact", "arguments": None}, "resolution": {"runtime": "fixed"}}
        arguments.update(changes)
        return admit_computation(self.store, "run", **arguments)

    def test_fixed_input_is_reused_by_reference_and_new_cause_is_independent(self):
        first = self.admit()
        self.assertEqual(self.admit(), first)
        self.assertEqual(read_computation(self.store, first["computation_id"]), first)
        self.assertIsNone(first["finished_at"])
        self.assertNotIn("output", first)
        second = self.admit(cause_key="permission-2")
        self.assertNotEqual(first["computation_id"], second["computation_id"])
        self.assertEqual(first["input_blob"], second["input_blob"])
        with database(self.store) as db, transaction(db):
            self.assertEqual(put_json(db, first["input"]), first["input_blob"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_changed_content_commits_issue_without_reinterpreting_new_pointer(self):
        first = self.admit()
        with self.assertRaises(IdentityConflict) as caught:
            self.admit(function_pointer="/does/not/exist", input={"new": True})
        self.assertEqual(read_computation(self.store, first["computation_id"]), first)
        with database(self.store) as db:
            issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (caught.exception.issue_id,)).fetchone()
            self.assertEqual(read_json(db, issue["evidence_blob"])["attempted"]["input"], {"new": True})

    def test_functions_require_declared_slot_and_evaluation_membership(self):
        other = register_definition(self.store, self.document, artifact_id="unrelated")["ref"]
        for changes in ({"owner_version": other}, {"function_pointer": "/spec/procedure"},
                        {"function_pointer": "/spec/missing"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.admit(**changes)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_computations").fetchone()[0], 0)

    def test_function_lookalike_inside_business_value_is_not_executable_slot(self):
        document = json.loads(json.dumps(self.document))
        document["spec"]["procedure"]["options_schema"] = True
        document["spec"]["procedure_options"] = {"embedded": self.function}
        version = register_definition(self.store, document, artifact_id="business-lookalike")["ref"]
        allocate_evaluation(self.store, version, self.runtime, run_id="lookalike", at=1)
        admit_evaluation(self.store, "lookalike", resolution={}, at=2)
        with self.assertRaisesRegex(ValueError, "declared FunctionRef"):
            admit_computation(self.store, "lookalike", purpose="other", owner_version=version,
                              function_pointer="/spec/procedure_options/embedded", cause_key="one", input=None, resolution={})

    def test_same_cause_concurrency_allocates_one_computation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.admit(), range(4)))
        self.assertTrue(all(result == results[0] for result in results))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_computations").fetchone()[0], 1)

    def test_null_output_and_null_error_are_distinct_write_once_results(self):
        success = self.admit()
        finished = finish_computation(self.store, success["computation_id"], output=None, at=3)
        self.assertIn("output", finished)
        self.assertIsNone(finished["output"])
        self.assertEqual(finish_computation(self.store, success["computation_id"], output=None, at=99), finished)
        with self.assertRaises(IdentityConflict):
            finish_computation(self.store, success["computation_id"], error=None, at=4)
        failure = self.admit(cause_key="failure")
        failed = finish_computation(self.store, failure["computation_id"], error=None, at=3)
        self.assertNotIn("output", failed)
        self.assertEqual(failed["finished_at"], 3)
        with self.assertRaises(IdentityConflict):
            finish_computation(self.store, failure["computation_id"], output=True, at=4)
        # Invalid authored output is evidence; the owning service judges its schema.
        bad_output = self.admit(cause_key="invalid-output")
        self.assertEqual(finish_computation(self.store, bad_output["computation_id"], output="not-a-boolean", at=3)["output"],
                         "not-a-boolean")

    def test_cause_ownership_and_finish_timestamp(self):
        request = accept_request(self.store, channel="service", scope_id="procedure", actor_run_id="procedure",
                                 request_id="read", method="read_artifact", params={"ref": None}, at=4)
        computation = self.admit(cause_journal_id=request["journal_id"])
        with self.assertRaisesRegex(ValueError, "precedes"):
            finish_computation(self.store, computation["computation_id"], output=True, at=3)
        allocate_evaluation(self.store, self.version, self.runtime, run_id="another", at=1)
        admit_evaluation(self.store, "another", resolution={}, procedure_run_id="another-procedure", at=2)
        request = accept_request(self.store, channel="service", scope_id="another-procedure", actor_run_id="another-procedure",
                                 request_id="read", method="read_artifact", params={"ref": None}, at=4)
        with self.assertRaisesRegex(ValueError, "another Evaluation"):
            self.admit(cause_key="wrong-owner", cause_journal_id=request["journal_id"])

    def test_payload_validation_and_stored_input_integrity(self):
        for changes in ({"input": {1: "invalid-key"}}, {"resolution": None}, {"input": float("nan")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.admit(**changes)
        row = self.admit()
        for arguments in ({}, {"output": None, "error": None}, {"output": float("inf")}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                finish_computation(self.store, row["computation_id"], **arguments)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b'null', row["input_blob"]))
        with self.assertRaisesRegex(ValueError, "digest"):
            read_computation(self.store, row["computation_id"])

    def test_caller_mutation_cannot_change_the_validated_result_copy(self):
        for key in ("output", "error"):
            row = self.admit(cause_key=key)
            supplied = {"value": 1}

            def mutate(db, identity):
                supplied["value"] = 2
                return get_run(db, identity)

            with patch("optpilot._evaluation_computations.get_run", side_effect=mutate):
                saved = finish_computation(self.store, row["computation_id"], **{key: supplied}, at=4)
            self.assertEqual(saved[key], {"value": 1})


if __name__ == "__main__":
    unittest.main()
