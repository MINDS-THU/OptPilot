"""Ledger cutoff and replay checks. Native execution has a separate opt-in test."""

from copy import deepcopy
import os
import time
import unittest
from unittest.mock import Mock, patch

import test_batch_execution as batch
import test_evaluation_calls as calls
import test_evaluation_measurements as measurements
import test_evaluation_results as results
import test_function_runtime as functions
from optpilot._docker_execution_contract import FORMAT
from optpilot._evaluation_computations import admit_computation
from optpilot._evaluation_budget_reservations import BudgetAdmissionRejected
from optpilot._evaluation_execution_deadlines import execution_deadline, hard_terminal, validate_preparation
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_measurements import (
    MeasurementRejected, admit_measurement, read_measurement, stage_control_change,
)
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_results import ScoreRejected, admit_score
from optpilot._evaluation_wall_time import WallTimeAdmissionRejected
from optpilot._experiment_store import database
from optpilot.function_runtime import resolve_function_runtime, run_computation


def hard(seconds, participant=None):
    value = {"meter": "wall_time_seconds", "enforcement": "hard", "limit": seconds}
    if participant:
        value["participant"] = participant
    return value


def control_clock():
    return patch("optpilot._evaluation_wall_time.finite_time", side_effect=lambda at=None: 7 if at is None else at)


class ExecutionDeadlineTests(unittest.TestCase):
    def setup_measurements(self, duration):
        fixture = measurements.EvaluationMeasurementTests()
        save = fixture.save

        def register(document, name):
            if document["kind"] == "Evaluation":
                document["spec"]["budget"]["limits"] = [hard(100), hard(duration, "participant")]
            return save(document, name)

        fixture.save = register
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def setup_scores(self, *limits):
        fixture = results.EvaluationResultsTest()
        launch = fixture.launch

        def start(name, spec):
            spec["budget"]["limits"] = list(limits)
            return launch(name, spec)

        fixture.launch = start
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def test_original_admission_replays_but_new_measurement_is_forbidden_at_deadline(self):
        f = self.setup_measurements(4)
        saved = f.admit()
        replay = admit_measurement(f.store, service_journal_id=f.journal(), coordinator_id="coordinator", at=8)
        self.assertEqual(replay, saved)
        with self.assertRaisesRegex(MeasurementRejected, "hard wall-time"):
            admit_measurement(f.store, service_journal_id=f.journal(f.request(submission_id="late")),
                              coordinator_id="coordinator", at=7)
        with database(f.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 1)

    def test_expiration_blocks_new_control_and_interval_but_not_revocation(self):
        f = self.setup_measurements(7)
        m = f.admit()
        key = m["assignments"][0]["assignment_id"]
        journal = f.control(m, True, stage=False, result=False)
        with self.assertRaises(WallTimeAdmissionRejected):
            stage_control_change(f.store, key, adapter_journal_id=journal, coordinator_id="coordinator", at=10)
        self.assertIsNone(read_measurement(f.store, m["measurement_id"])["assignments"][0]["pending_journal_id"])
        with control_clock():
            f.confirm(f.control(m, True))
        with self.assertRaises(WallTimeAdmissionRejected):
            f.start(m)
        f.close(m, "budget")
        self.assertTrue(any(item["path"].startswith("controls/") for item in evaluation_close_blockers(f.store, f.run)))
        f.confirm(f.control(m, False))
        self.assertEqual(f.finish(m, boundary=None)["status"], "cancelled")

    def test_delayed_confirmation_does_not_invent_a_late_boundary_or_hide_one(self):
        for end, expected in [(12, "completed"), (12.01, "failed")]:
            with self.subTest(end=end):
                f = self.setup_measurements(9)
                with control_clock():
                    m = f.running()
                f.close(m)
                f.confirm(f.control(m, False))
                observed = f.finish(m, boundary=measurements.boundary(0, end, None), at=70)
                self.assertEqual(observed["status"], expected)
                self.assertEqual(observed["closing_reason"], "procedure")
                self.assertEqual(observed["end"]["wall_time"], end)
                self.assertEqual(len(observed["issues"]), int(expected == "failed"))
                self.assertEqual(f.finish(m, boundary=observed["end"], at=80), observed)

    def test_expired_score_is_rejected_without_source_reads_and_replays_unchanged(self):
        f = self.setup_scores(hard(60), hard(7, "q"))
        f.measurement("other", participant="q")
        request = f.request("shared", ["m1", "other"])
        read = Mock(side_effect=AssertionError("expired score read sources"))
        for at in (10, 11):
            with self.assertRaises(ScoreRejected) as error:
                admit_score(f.store, request["journal_id"], resolve_sources=read, at=at)
            self.assertEqual(error.exception.result["error"]["code"], "budget_exhausted")
            self.assertEqual(lookup_request(f.store, request["journal_id"])["terminal_at"], 10)
        read.assert_not_called()
        self.assertEqual(f.admit(["m1"])["accepted_at"], 10)

    def test_slow_score_read_creates_no_partial_admission(self):
        f = self.setup_scores(hard(10))
        request = f.request("slow", ["m1", "m2"])
        read = Mock(side_effect=f.sources)
        with patch("optpilot._evaluation_results.finite_time", side_effect=[10, 10, 12, 12]), self.assertRaises(ScoreRejected):
            admit_score(f.store, request["journal_id"], resolve_sources=read)
        self.assertEqual(read.call_count, 1)
        with database(f.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_scores").fetchone()[0], 0)
        self.assertNotIn("score_admission", lookup_request(f.store, request["journal_id"])["progress"])

    def test_shared_score_deadline_includes_all_linked_measurements(self):
        f = self.setup_scores(hard(60), hard(20, "p"), hard(15, "q"))
        f.measurement("other", participant="q")
        score = f.admit(["m2", "m1", "other"])
        links = [{"kind": "measurement", "id": item} for item in score["measurement_ids"]]
        self.assertEqual(execution_deadline(f.store, f.run["id"], "function:test", links, score["service_journal_id"]), 18)
        replay = admit_score(f.store, score["service_journal_id"], resolve_sources=Mock(side_effect=AssertionError), at=103)
        self.assertEqual(replay, score)

    @unittest.skipUnless(os.name == "posix", "POSIX function locks")
    def test_admitted_score_cannot_launch_expired_or_unqualified_worker(self):
        for duration, code in [(30, "deadline_expired"), (time.time() + 60, "budget_admission_rejected")]:
            with self.subTest(code=code):
                f = self.setup_scores(hard(duration, "p"))
                score = f.admit(["m1"])
                backend = functions.BackendDouble(f)
                fixed = resolve_function_runtime(f.store, f.run["id"], owner_version=f.task,
                    function_pointer="/spec/score/compute", input=score["input"], backend=backend)
                computation = admit_computation(f.store, f.run["id"], purpose="score", owner_version=f.task,
                    function_pointer="/spec/score/compute", cause_key="score:" + score["score_id"],
                    input=score["input"], resolution=fixed, cause_journal_id=score["service_journal_id"])
                observed = run_computation(f.store, computation["computation_id"], backend=backend)
                self.assertEqual(observed["error"]["code"], code)
                self.assertEqual(observed["attempts"], [])
                self.assertEqual(backend.effects, set())
                self.assertEqual(run_computation(f.store, computation["computation_id"], backend=None), observed)

    def test_call_checked_again_immediately_before_outgoing_intent(self):
        f = calls.EvaluationCallsTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        with control_clock():
            f.configure(budget={"limits": [hard(13)]})
        original = f.bind(f.call())
        self.assertEqual(f.prepare(original, f.proofs(original))["state"]["status"], "rejected")
        f.assert_no_intent(original)

    @unittest.skipUnless(os.name == "posix", "POSIX broker locks")
    def test_saved_call_with_expired_window_never_submits_and_rejection_is_durable(self):
        f = batch.BatchExecutionTests()
        self.addCleanup(f.doCleanups)
        f.budget = {"limits": [hard(30)]}
        with control_clock():
            f.setUp()
        denied = f.broker.submit(f.intent)
        self.assertEqual(denied["status"], "rejected")
        self.assertEqual(f.make_broker().submit(f.intent), denied)
        self.assertEqual(f.make_broker().inspect(f.intent), denied)
        self.assertEqual(f.make_broker().cancel(f.intent, "cancel")["snapshot"], denied)
        self.assertEqual(f.backend.submissions, [])

    def test_terminal_evidence_cannot_omit_cleanup_or_round_away_a_late_nanosecond(self):
        stop = {"deadline": 120, "finished_at": "1970-01-01T00:02:00Z", "on_time": True}
        native = {"hard_stop": stop, "restart_count": 0, "image_id": "image", "created_at": "1970-01-01T00:01:40Z",
                  "state": {"Running": False, "Paused": False, "Restarting": False, "Dead": False, "Pid": 0,
                            "Status": "exited", "ExitCode": 0, "StartedAt": "1970-01-01T00:01:42Z",
                            "FinishedAt": stop["finished_at"]}}
        execution = {"request": {"format": FORMAT, "hard_deadline": 120, "image_id": "image"},
                     "backend_execution_id": "id", "state": {"uncertainty": False, "status": "succeeded", "native": native}}
        self.assertTrue(hard_terminal(execution))
        for field in ("restart_count", "state", "created_at", "hard_stop"):
            bad = deepcopy(execution)
            del bad["state"]["native"][field]
            self.assertFalse(hard_terminal(bad))
        native["state"]["FinishedAt"] = "1970-01-01T00:02:00.000000001Z"
        self.assertFalse(hard_terminal(execution))

    def test_pre_start_refusal_requires_original_identity_cutoff_and_mode(self):
        native = {"reason": "deadline_expired", "enforcement": "hard", "deadline": 120,
                  "observed_at": 118, "prevented": "start", "container_id": "id"}
        execution = {"request": {"format": FORMAT, "hard_deadline": 120}, "backend_execution_id": "id",
                     "state": {"uncertainty": False, "status": "rejected", "native": native}}
        self.assertTrue(hard_terminal(execution))
        for change in ({"deadline": 130}, {"prevented": "create"}, {"container_id": "other"},
                       {"observed_at": 117.999}, {"enforcement": "admission"}):
            with self.subTest(change=change):
                altered = deepcopy(execution)
                altered["state"]["native"].update(change)
                self.assertFalse(hard_terminal(altered))

    def test_guarded_preparation_preserves_baseline_and_original_deadline(self):
        base = {"ready": True, "estimates": {}, "versions": ["worker"], "issues": [],
                "request": {"format": FORMAT, "input": {"source": "original"}, "image_id": "fixed"}}
        guarded = {**base, "request": {**base["request"], "hard_deadline": 120, "host_guard": "pid1-usr1.v1",
                                       "hard_clock": {"kind": "fixture"}}}
        validate_preparation(guarded, base, 120)
        for change in ({"hard_deadline": 121}, {"host_guard": "different"}, {"hard_clock": None},
                       {"input": {}}, {"image_id": "other"}):
            with self.subTest(change=change), self.assertRaises(BudgetAdmissionRejected):
                validate_preparation({**guarded, "request": {**guarded["request"], **change}}, base, 120)
        with self.assertRaises(BudgetAdmissionRejected):
            validate_preparation({**guarded, "versions": ["other"]}, base, 120)

    def test_mixed_modes_never_silently_drop_part_of_the_budget(self):
        f = self.setup_scores(hard(60), {**hard(40), "enforcement": "admission"})
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Combined"):
            execution_deadline(f.store, f.run["id"], "function:test", [], None)
