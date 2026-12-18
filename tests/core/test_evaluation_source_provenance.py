"""Selected raw records stay attached to frozen inputs, including failures."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import test_evaluation_calls as calls_fixture
import test_evaluation_sources as sources_fixture
from optpilot._evaluation_computations import (
    admit_computation, computation_measurement_ids, finish_computation,
)
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_records import _record_view
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_results import admit_score
from optpilot._evaluation_sources import (
    _attach_source_snapshot, read_function_sources, score_source_resolver,
)
from optpilot._evaluation_store import record_issue
from optpilot._experiment_store import database, encode, transaction
from test_evaluation_results import boundary


class SourceProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.f = sources_fixture.EvaluationSourcesTests()
        original_save = self.f.save

        def save(name, kind, spec):
            spec = deepcopy(spec)
            if kind == "Task":
                latest = {"kind": "events", "name": "tick", "take": "latest", "window": "measurement", "missing": "pass"}
                self.f.score_override = {"sources": {"latest": latest, "p": {"kind": "parameters"}}}
                spec["context"]["sources"] = {"latest": {**latest, "window": "system"}, "p": {"kind": "parameters"}}
            elif kind == "TaskInstance":
                spec["parameters"] = {"record_id": "business-only", "payload": {"record_id": "also-data"}}
                spec["background"]["checks"] = [{"sources": {
                    "history": {"kind": "events", "name": "tick", "take": "history", "window": "system", "missing": "pass"},
                    "required": {"kind": "parameters", "pointer": "/absent"}}, "compute": self.f.function}]
            return original_save(name, kind, spec)

        self.f.save = save
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store

    def metadata(self):
        return read_measurement(self.store, "m1")

    def test_global_submission_without_request_retains_identity_and_verifies_frozen_digest(self):
        measurement = self.metadata()
        self.assertEqual(measurement["submission"], {"id": "m1"})
        self.assertEqual(measurement["submission_id"], "submission-m1")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET submission_digest='changed' WHERE measurement_id='m1'")
        with self.assertRaisesRegex(ValueError, "submission content integrity failure"):
            self.metadata()

    def score(self, identity="score", resolver=None):
        request = self.f.request(identity, ["m1"])
        return admit_score(self.store, request["journal_id"], resolve_sources=resolver or
                           score_source_resolver(senders_by_measurement={"m1": ["allowed"]}), at=10)

    def source(self, slot="context"):
        cut = boundary(2, 4)
        if slot == "initial_check":
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_measurements SET status='preparing',start_json=NULL,end_json=NULL WHERE measurement_id='m1'")
        context = {"measurement_id": "m1", "measurement_start": None if slot == "initial_check" else cut,
                   "measurement_end": None, "read_at": cut, "interval": {"start": cut, "end": cut}}
        return read_function_sources(self.store, "m1", slot=slot, context=context, sender_ids=["allowed"],
                                     condition_index=0 if slot == "initial_check" else None)

    def computation(self, snapshot, *, cause="source", **changes):
        arguments = {"purpose": "initial_check" if "/checks/" in snapshot["function_pointer"] else "context",
                     "owner_version": snapshot["owner_version"], "function_pointer": snapshot["function_pointer"],
                     "cause_key": cause, "input": snapshot["input"], "resolution": {}, "source_measurement_id": "m1"}
        arguments.update(changes)
        return admit_computation(self.store, self.f.run["id"], **arguments)

    def test_latest_only_attaches_selected_original_and_keeps_prior_superseded_uses(self):
        unused = self.f.add(3)
        chosen = self.f.add(4)
        selected = self.f.resolve()
        self.assertEqual(selected["evidence"]["record_ids"], [chosen])
        first = self.score()
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        self.assertNotIn(unused, self.metadata()["record_ids"])
        later = self.f.add(5, time=7)
        self.assertEqual(self.score(), first)
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        second = self.score("second")
        proof = lookup_request(self.store, second["service_journal_id"])["progress"]["score_admission"]["samples"][0]
        self.assertEqual(proof["record_ids"], [later])
        self.assertEqual(self.metadata()["record_ids"], [chosen, later])
        self.assertEqual(self.metadata()["execution_use"], [])

    def test_score_missing_required_source_still_attaches_available_records(self):
        chosen = self.f.add(3)
        resolver = score_source_resolver(senders_by_measurement={"m1": ["allowed"]})

        def missing(db, measurement, context):
            value = resolver(db, measurement, context)
            value["sources"]["p"] = {"available": False}
            value["evidence"]["errors"]["p"] = "Unavailable to the authorized reader."
            return value

        score = self.score(resolver=missing)
        self.assertEqual(score["result"]["status"], "incomplete")
        self.assertIsNone(score["computation_id"])
        self.assertEqual(self.metadata()["record_ids"], [chosen])

    def test_score_report_failure_rolls_back_record_attachment_with_input(self):
        self.f.add(3)
        with patch("optpilot._evaluation_results._refresh_report_if_supported", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.score()
        self.assertEqual(self.metadata()["record_ids"], [])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_scores").fetchone()[0], 0)

    def test_forged_latest_payload_extra_evidence_and_record_after_wall_cut_reject(self):
        first = self.f.add(3)
        chosen = self.f.add(4)
        future = self.f.add(5, time=11)
        resolver = score_source_resolver(senders_by_measurement={"m1": ["allowed"]})

        def changed(mode):
            def resolve(db, measurement, context):
                value = resolver(db, measurement, context)
                if mode == "payload":
                    value["sources"]["latest"]["value"]["payload"]["data"] = "forged"
                elif mode == "extra":
                    value["evidence"]["record_ids"] = [first, chosen]
                else:
                    row = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (future,)).fetchone()
                    value["sources"]["latest"]["value"] = _record_view(db, row)
                    value["evidence"]["record_ids"] = [future]
                return value
            return resolve

        for mode in ("payload", "extra", "wall_time"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.score(mode, resolver=changed(mode))
            self.assertEqual(self.metadata()["record_ids"], [])

    def test_context_input_attaches_latest_before_failure_and_ignores_parameter_lookalikes(self):
        self.f.add(1, time=3)
        chosen = self.f.add(2, time=4)
        snapshot = self.source()
        computation = self.computation(snapshot)
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        self.assertEqual(computation_measurement_ids(self.store, computation["computation_id"]), ["m1"])
        finish_computation(self.store, computation["computation_id"], error="actual function failed", at=5)
        self.computation(snapshot)
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        self.assertEqual(self.metadata()["condition_records"], [])

    def test_initial_check_freezes_selected_records_and_computation_before_false_result(self):
        chosen = self.f.add(1, time=3)
        snapshot = self.source("initial_check")
        computation = self.computation(snapshot)
        finish_computation(self.store, computation["computation_id"], output=False, at=5)
        self.assertEqual(self.metadata()["condition_records"], [computation["computation_id"]])
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        # Subsequent boundary publication must not erase a frozen check's owner.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET start_json=? WHERE measurement_id='m1'", (encode(boundary(2, 6)),))
        self.assertEqual(computation_measurement_ids(self.store, computation["computation_id"]), ["m1"])
        self.computation(snapshot)
        self.assertEqual(self.metadata()["condition_records"], [computation["computation_id"]])

    def test_source_admission_rejects_wrong_owner_measurement_and_rolls_back_on_insert_failure(self):
        self.f.add(1, time=3)
        snapshot = self.source()
        for changes in ({"source_measurement_id": "m2"}, {"owner_version": self.f.instance}, {"purpose": "initial_check"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.computation(snapshot, **changes)
        with database(self.store) as db, transaction(db):
            db.execute("""CREATE TRIGGER refuse_calculation BEFORE INSERT ON evaluation_computations
                BEGIN SELECT RAISE(ABORT,'test admission cut'); END""")
        with self.assertRaisesRegex(Exception, "admission cut"):
            self.computation(snapshot)
        self.assertEqual(self.metadata()["record_ids"], [])

    def test_precomputation_source_failure_attaches_only_available_values_atomically(self):
        chosen = self.f.add(1, time=3)
        snapshot = self.source("initial_check")
        self.assertEqual(snapshot["missing_error"], ["required"])
        with self.assertRaisesRegex(RuntimeError, "failure cut"):
            with database(self.store) as db, transaction(db):
                _attach_source_snapshot(db, "m1", snapshot)
                raise RuntimeError("failure cut")
        self.assertEqual(self.metadata()["record_ids"], [])
        with database(self.store) as db, transaction(db):
            _attach_source_snapshot(db, "m1", snapshot)
            record_issue(db, "batch_measurement_failure", {"measurement_id": "m1", "sources": snapshot},
                         evaluation_run_id=self.f.run["id"], system_id="system-one")
        self.assertEqual(self.metadata()["record_ids"], [chosen])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_computations").fetchone()[0], 0)

    def test_score_association_requires_original_admission_and_exact_frozen_input(self):
        score = self.score()
        arguments = {"purpose": "score", "owner_version": self.f.task, "function_pointer": "/spec/score/compute",
                     "input": score["input"], "resolution": {}, "cause_journal_id": score["service_journal_id"]}
        row = admit_computation(self.store, self.f.run["id"], cause_key="score", **arguments)
        self.assertEqual(computation_measurement_ids(self.store, row["computation_id"]), ["m1"])
        for index, changes in enumerate(({"input": {"samples": []}}, {"cause_journal_id": None},
                                         {"function_pointer": "/spec/context/project"})):
            row = admit_computation(self.store, self.f.run["id"], cause_key="bad-score-" + str(index), **{**arguments, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                computation_measurement_ids(self.store, row["computation_id"])

    def test_other_calculation_business_context_never_infers_measurement(self):
        row = admit_computation(self.store, self.f.run["id"], purpose="permissions",
            owner_version=self.f.run["evaluation"], function_pointer="/spec/permissions", cause_key="business",
            input={"context": {"measurement_id": "m1"}, "samples": [{"context": {"measurement_id": "m2"}}]}, resolution={})
        self.assertEqual(computation_measurement_ids(self.store, row["computation_id"]), [])


class CallComputationProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.f = calls_fixture.EvaluationCallsTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.configure(mapped=True, decision="")
        self.store = self.f.store

    def test_exact_call_map_scope_and_permissions_associate_before_submission(self):
        call = self.f.call()
        mapped = self.f.compute(call, "map", output=2, finished_at=12.5)
        self.assertEqual(computation_measurement_ids(self.store, mapped), [call["measurement_id"]])
        call = self.f.bind(call, map_computation_id=mapped)
        for identity in self.f.proofs(call).values():
            self.assertEqual(computation_measurement_ids(self.store, identity), [call["measurement_id"]])
        self.assertIsNone(call["adapter_journal_id"])

    def test_call_association_rejects_forged_cause_slot_and_exact_input(self):
        call = self.f.call()
        for changes in ({"cause_key": "business:" + call["call_id"] + ":map"},
                        {"cause_key": "call:absent:map"}, {"input_override": {"context": {"measurement_id": call["measurement_id"]}}},
                        {"pointer": "/spec/context/project"}):
            # A fresh cause avoids testing identity conflicts instead of ownership.
            with self.subTest(changes=changes):
                identity = self.f.compute(call, "map", output=2, **changes)
                with self.assertRaises(ValueError):
                    computation_measurement_ids(self.store, identity)
                with database(self.store) as db, transaction(db):
                    db.execute("DELETE FROM evaluation_computations WHERE computation_id=?", (identity,))


if __name__ == "__main__":
    unittest.main()
