"""Read-only bounded search queries preserve scope and exact score/feedback."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import evaluation_search as search
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_store import read_definition, register_definition
from optpilot.evaluation_ledger import allocate_evaluation
from evaluation_search_fixture import seed_search_fixture


class EvaluationSearchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.fixture = seed_search_fixture(self.store, self.root / "source")
        self.version = self.fixture["evaluation_version"]
        self.run = self.fixture["run"]

    def page(self, kind="trial", **changes):
        options = {"participant": "search", "kind": kind, **changes}
        return search.evaluation_search_page(self.store, self.version, self.run, **options)

    def detail(self, kind="trial", identity=None, **changes):
        if identity is None:
            identity = {"trial": self.fixture["completed_trial"], "generator": self.fixture["actor"], "selection": "selection"}[kind]
        return search.evaluation_search_detail(self.store, self.version, self.run,
            **{"participant": "search", "kind": kind, "identity": identity, **changes})

    def edit(self, sql, values=()):
        with database(self.store) as db, transaction(db):
            db.execute(sql, values)

    def test_all_kinds_overview_exact_numbers_independent_score_and_feedback(self):
        overview = search.evaluation_search_overview(self.store, self.version, self.run)
        self.assertEqual([item["participant"] for item in overview["participants"]], ["other", "search"])
        for kind in ("generator", "trial", "selection"):
            page = self.page(kind)
            detail = self.detail(kind)
            self.assertEqual(page["status"], "available")
            self.assertEqual(detail["status"], "available")
            self.assertEqual(detail["metadata"], page["page"]["items"][0])
            self.assertNotIn("never expose", json.dumps(detail))
            self.assertNotIn("credentials", json.dumps(detail))
        detail = self.detail()["detail_json"]
        self.assertIn("9007199254740993", detail)
        value = json.loads(detail)
        self.assertEqual(value["completion"]["scores"][0]["value"], 9007199254740993)
        self.assertEqual(value["result"]["feedback"], {"rank": 7})
        self.assertEqual(value["feedback_attempts"][0]["feedback_succeeded"], True)
        self.assertEqual(json.loads(self.detail("generator")["detail_json"])["finished_candidates"], [self.fixture["candidate"]])
        self.assertEqual(json.loads(self.detail("selection")["detail_json"])["evidence"], ["trial-measurement"])

    def test_stable_pages_and_bound_cursors(self):
        first = self.page(limit=3)["page"]
        cursor = first["next_cursor"]
        for changes in ({"participant": "other"}, {"kind": "generator"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "Invalid cursor"):
                self.page(cursor=cursor, **changes)
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            search.evaluation_search_page(self.store, self.version, "other-run", participant="search", kind="trial", cursor=cursor)
        # Create a later row without publishing effects; an old cursor excludes it.
        self.edit("""INSERT INTO evaluation_trial_submissions(submission_id,evaluation_run_id,actor_run_id,participant,
            candidate_version,instance_version,service_journal_id,request_blob,request_digest,accepted_at,current_result_json)
            SELECT 'later',evaluation_run_id,actor_run_id,participant,candidate_version,instance_version,
            (SELECT journal_id FROM evaluation_requests WHERE method='publish_candidate' LIMIT 1),request_blob,request_digest,
            accepted_at,current_result_json FROM evaluation_trial_submissions WHERE submission_id=?""", (self.fixture["submissions"][0],))
        found = [item["id"] for item in first["items"]]
        while cursor:
            page = self.page(limit=3, cursor=cursor)["page"]
            found.extend(item["id"] for item in page["items"])
            cursor = page["next_cursor"]
        self.assertEqual(found, list(reversed(self.fixture["submissions"])))
        self.assertNotIn("later", found)

    def test_scope_and_invalid_requests_rejected(self):
        with self.assertRaises(ValueError):
            search.evaluation_search_overview(self.store, self.fixture["other_version"], self.run)
        for changes in ({"participant": "direct"}, {"participant": "missing"}, {"participant": ""}, {"kind": "unknown"},
                        {"limit": 11}, {"limit": True}, {"limit": 0}, {"participant": "bad\0name"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.page(**changes)
        for kind, identity in (("trial", "other-run-search-trial-0"), ("generator", "other-run-search"),
                               ("trial", "search-run-other-trial-0"), ("selection", "unknown")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.detail(kind, identity)
        for size in (0, 65537, True):
            with self.assertRaises(ValueError):
                self.detail(max_bytes=size)

    def test_absent_and_empty_ledgers_are_not_written_and_no_program_executes(self):
        missing = self.root / "absent"
        with self.assertRaises(FileNotFoundError):
            search.evaluation_search_overview(missing, self.version, self.run)
        self.assertFalse(missing.exists())
        ledger = self.store / "experiments.sqlite3"
        before = hashlib.sha256(ledger.read_bytes()).hexdigest()
        with patch("subprocess.Popen", side_effect=AssertionError("must never execute")):
            for kind in ("trial", "generator", "selection"):
                self.page(kind)
                self.detail(kind)
                empty = search.evaluation_search_page(self.store, self.version, self.fixture["empty_run"], participant="search", kind=kind)
                self.assertEqual(empty["page"]["items"], [])
        self.assertEqual(hashlib.sha256(ledger.read_bytes()).hexdigest(), before)
        # SQLite mode=ro may create transient WAL/SHM bookkeeping sidecars.
        # The ledger itself and all logical records remain unchanged.
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_detail_boundary_and_overlarge_state_are_explicit(self):
        full = self.detail()
        size = len(full["detail_json"].encode("utf-8"))
        self.assertEqual(self.detail(max_bytes=size), full)
        self.assertEqual(self.detail(max_bytes=size - 1)["status"], "too_large")
        self.edit("UPDATE evaluation_actors SET state_json=? WHERE run_id=?", (encode({"status": "x" * 70000}), self.fixture["actor"]))
        self.assertEqual(self.page("generator")["status"], "query_too_large")
        self.assertEqual(self.detail("generator")["status"], "query_too_large")
        self.edit("UPDATE evaluation_actors SET state_json=? WHERE run_id=?", (encode({"status": "running", "private": "must not expose"}), self.fixture["actor"]))
        with self.assertRaisesRegex(ValueError, "invalid fields"):
            self.detail("generator")

    def test_overview_participant_bound_and_sql_work_budget(self):
        document = read_definition(self.store, self.version)["document"]
        document["spec"]["participants"] = {str(index): self.fixture["generator"] for index in range(101)}
        document["spec"]["trials"] = {}
        ref = register_definition(self.store, document, artifact_id="large-evaluation")["ref"]
        runtime = {"$schema": document["$schema"], "kind": "RuntimeSettings", "spec": {
            "backends": {"local": {"adapter": document["spec"]["procedure"], "config": None, "credentials": {}}},
            "participants": {str(index): {"generator": "local"} for index in range(101)}}}
        allocate_evaluation(self.store, ref, runtime, run_id="many", at=1)
        self.assertEqual(search.evaluation_search_overview(self.store, ref, "many")["status"], "query_too_large")
        with patch.object(search, "_SQL_STEPS", 0):
            self.assertEqual(self.page()["status"], "query_too_large")

    def test_actor_and_feedback_cross_scope_corruption_rejected(self):
        self.edit("UPDATE evaluation_trial_submissions SET actor_run_id='other-run-search' WHERE submission_id=?", (self.fixture["completed_trial"],))
        with self.assertRaisesRegex(ValueError, "Generator identity"):
            self.page()
        self.edit("UPDATE evaluation_trial_submissions SET actor_run_id=? WHERE submission_id=?", (self.fixture["actor"], self.fixture["completed_trial"]))
        self.edit("UPDATE evaluation_computations SET evaluation_run_id='other-run' WHERE computation_id='feedback-computation'")
        with self.assertRaisesRegex(ValueError, "computation scope"):
            self.detail()

    def test_wrong_trial_request_completion_and_measurement_links_rejected(self):
        with database(self.store) as db, transaction(db):
            blob = put_json(db, {"submission_id": self.fixture["submissions"][0], "completion": {"status": "succeeded", "measurement_ids": [], "scores": []}})
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id=?", (blob, self.fixture["feedback_journal"]))
        with self.assertRaisesRegex(ValueError, "another trial"):
            self.detail()

    def test_tampered_result_score_and_blob_are_rejected(self):
        self.edit("UPDATE evaluation_scores SET candidate_version=? WHERE score_id='trial-score'", (self.fixture["generator"],))
        with self.assertRaisesRegex(ValueError, "score scope"):
            self.detail()
        self.edit("UPDATE evaluation_scores SET candidate_version=?,result_json=? WHERE score_id='trial-score'", (self.fixture["candidate"], encode({"value": 1})))
        with self.assertRaisesRegex(ValueError, "saved result"):
            self.detail()

    def test_exact_decimal_comparison_detects_rounding_collisions(self):
        def raw(value):
            return '{"score_id":"trial-score","measurement_ids":["trial-measurement"],"status":"complete","value":' + value + '}'
        from optpilot.definition_resources import store_file
        with database(self.store) as db, transaction(db):
            completion = '{"status":"succeeded","measurement_ids":["trial-measurement"],"scores":[' + raw('9007199254740993.1') + ']}'
            blob = store_file(db, completion.encode())["ref"]
            db.execute("UPDATE evaluation_trial_completions SET completion_blob=?", (blob,))
            params = '{"submission_id":' + json.dumps(self.fixture["completed_trial"]) + ',"completion":' + completion + '}'
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id=?", (store_file(db, params.encode())["ref"], self.fixture["feedback_journal"]))
            db.execute("UPDATE evaluation_scores SET result_json=? WHERE score_id='trial-score'", (raw('9007199254740993.2'),))
        with self.assertRaisesRegex(ValueError, "saved result"):
            self.detail()
        self.edit("UPDATE evaluation_scores SET result_json=? WHERE score_id='trial-score'", (raw('9007199254740993.1'),))
        self.assertIn('9007199254740993.1', self.detail()["detail_json"])

    def test_boolean_and_numeric_score_values_are_not_equal(self):
        with database(self.store) as db, transaction(db):
            completion = {"status": "succeeded", "measurement_ids": ["trial-measurement"], "scores": [{
                "score_id": "trial-score", "measurement_ids": ["trial-measurement"], "status": "complete", "value": 1}]}
            db.execute("UPDATE evaluation_trial_completions SET completion_blob=?", (put_json(db, completion),))
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id=?", (put_json(db, {
                "submission_id": self.fixture["completed_trial"], "completion": completion}), self.fixture["feedback_journal"]))
            db.execute("UPDATE evaluation_scores SET result_json=? WHERE score_id='trial-score'", (encode({**completion["scores"][0], "value": True}),))
        with self.assertRaisesRegex(ValueError, "saved result"):
            self.detail()

    def test_publication_original_candidate_is_verified(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id=(SELECT service_journal_id FROM evaluation_generator_publications LIMIT 1)",
                (put_json(db, {"candidate": {"implementations": []}}),))
        with self.assertRaisesRegex(ValueError, "Published Candidate"):
            self.detail("generator")

    def test_feedback_is_exact_saved_output_and_completion_error_is_allowed(self):
        with database(self.store) as db, transaction(db):
            row = db.execute("SELECT bytes FROM blobs WHERE id=(SELECT completion_blob FROM evaluation_trial_completions)").fetchone()
            completion = json.loads(bytes(row[0]))
            completion["error"] = "Partial outcome retained independently of feedback."
            db.execute("UPDATE evaluation_trial_completions SET completion_blob=?", (put_json(db, completion),))
            db.execute("UPDATE evaluation_requests SET params_blob=? WHERE journal_id=?", (put_json(db, {
                "submission_id": self.fixture["completed_trial"], "completion": completion}), self.fixture["feedback_journal"]))
        self.assertEqual(self.detail()["status"], "available")
        self.edit("UPDATE evaluation_trial_submissions SET current_result_json=json_set(current_result_json,'$.feedback.rank',8) WHERE submission_id=?",
                  (self.fixture["completed_trial"],))
        with self.assertRaisesRegex(ValueError, "computation output"):
            self.detail()

    def test_selection_actor_final_list_cannot_disagree_with_finish(self):
        self.edit("UPDATE evaluation_actors SET finished_candidates_json='[]' WHERE run_id=?", (self.fixture["actor"],))
        with self.assertRaisesRegex(ValueError, "final list"):
            self.detail("selection")

    def test_trial_measurement_owner_and_generator_finish_receipt_checked(self):
        self.edit("UPDATE evaluation_measurements SET participant='other' WHERE measurement_id='trial-measurement'")
        with self.assertRaisesRegex(ValueError, "differs from its trial"):
            self.detail()
        self.edit("DELETE FROM evaluation_generator_finishes")
        with self.assertRaisesRegex(ValueError, "receipt and candidate list"):
            self.page("generator")

    def test_selection_wrong_provenance_and_foreign_evidence_rejected(self):
        self.edit("UPDATE evaluation_candidate_selections SET provenance_json=?", (encode({"kind": "finish", "generator_run_id": "other-run-search", "service_journal_id": self.fixture["feedback_journal"]}),))
        with self.assertRaisesRegex(ValueError, "Generator identity"):
            self.detail("selection")

    def test_oversized_reference_is_refused_before_reading_contents(self):
        import sqlite3
        with sqlite3.connect(self.store / "experiments.sqlite3") as db:
            db.execute("UPDATE evaluation_generator_publications SET service_journal_id=?", ("x" * 70000,))
        self.assertEqual(self.detail("generator")["status"], "too_large")


if __name__ == "__main__":
    unittest.main()
