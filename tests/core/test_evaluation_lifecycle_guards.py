"""Fresh-work fences preserve original identities and late evidence acquisition."""

import unittest

import test_evaluation_lifecycle as lifecycle_fixture
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._evaluation_lifecycle import record_evaluation_activity_end, seal_evaluation
from optpilot._evaluation_measurements import stage_control_change
from optpilot._evaluation_requests import accept_request, lookup_request
from optpilot._evaluation_results import admit_score, trigger_report
from optpilot._experiment_store import database, transaction
from optpilot.evaluation_ledger import admit_candidate, read_evaluation


class EvaluationLifecycleGuardTests(unittest.TestCase):
    def setUp(self):
        self.l = lifecycle_fixture.EvaluationLifecycleTests()
        self.l.setUp()
        self.addCleanup(self.l.doCleanups)
        self.f, self.store, self.run = self.l.f, self.l.store, self.l.run

    def end(self):
        self.l.cleanup()
        return record_evaluation_activity_end(self.store, self.run, at=20)

    def force_fence(self):
        # Exercise stale-worker admission checks independently of the close
        # gate's broader readiness checks; no provider is dispatched here.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET activity_ended_at=20 WHERE id=?", (self.run,))

    def computation(self, cause):
        return admit_computation(self.store, self.run, purpose="permissions", owner_version=self.f.evaluation,
            function_pointer="/spec/permissions", cause_key=cause, input={}, resolution={})

    def test_candidate_retry_survives_end_but_new_identity_is_fenced(self):
        self.end()
        saved = admit_candidate(self.store, self.run, "participant", self.f.candidate, self.f.task,
                                candidate_run_id=self.f.candidate_run, at=0)
        self.assertEqual(saved["closed_at"], 14)
        with self.assertRaisesRegex(ValueError, "activity has not ended"):
            admit_candidate(self.store, self.run, "participant", self.f.candidate, self.f.task,
                            candidate_run_id="new-candidate", at=21)
        with database(self.store) as db:
            self.assertIsNone(db.execute("SELECT * FROM evaluation_candidate_runs WHERE id='new-candidate'").fetchone())

    def test_computation_retry_and_saved_output_survive_end_new_cause_is_fenced(self):
        old = self.computation("old")
        complete = finish_computation(self.store, old["computation_id"], output=None, at=10)
        self.end()
        self.assertEqual(self.computation("old"), complete)
        with self.assertRaisesRegex(ValueError, "activity has not ended"):
            self.computation("new")
        self.assertEqual(finish_computation(self.store, old["computation_id"], output=None, at=0), complete)

    def test_execution_retry_and_result_acquisition_survive_end_new_allocation_fenced(self):
        self.end()
        old = self.l.execution(at=0)
        self.assertEqual(old["execution_id"], "procedure-execution")
        updated = update_execution(self.store, "procedure-execution", result={"status": "available", "value": None,
            "usage": [], "issues": []}, at=21)
        self.assertEqual(updated["result"]["value"], None)
        with self.assertRaisesRegex(ValueError, "new backend execution"):
            self.l.execution(identity="fresh", actor=False, at=22)

    def test_shared_execution_checks_all_explicit_owners_and_cause_owner(self):
        old = self.l.execution()
        self.l.execution_end()
        # cleanup's preparation is an exact retry, not a second execution.
        self.end()
        other = self.f.fixture.launch("other", self.f.evaluation)
        kwargs = {key: old[key] for key in ("backend_binding", "backend_description", "input", "prepared")}
        with self.assertRaisesRegex(ValueError, "new backend execution"):
            prepare_execution(self.store, submission_id="shared", links=[
                {"kind": "evaluation_run", "id": other}, {"kind": "evaluation_run", "id": self.run}], at=22, **kwargs)
        journal = accept_request(self.store, channel="service", scope_id=self.f.procedure, actor_run_id=self.f.procedure,
            evaluation_run_id=self.run, request_id="late-query", method="get_report", params={}, at=22)["journal_id"]
        with self.assertRaisesRegex(ValueError, "new backend execution"):
            prepare_execution(self.store, submission_id="cause-only", links=[], cause_journal_id=journal, at=23, **kwargs)

    def test_measurement_retry_and_control_receipt_survive_fence_new_admission_blocked(self):
        measurement = self.f.admit()
        journal = self.f.control(measurement, True)
        self.f.confirm(journal)
        self.force_fence()
        saved = self.f.admit()
        self.assertEqual(saved["measurement_id"], measurement["measurement_id"])
        stage_control_change(self.store, measurement["assignments"][0]["assignment_id"], adapter_journal_id=journal,
                             coordinator_id="coordinator")
        with self.assertRaisesRegex(ValueError, "active admitted procedure"):
            self.f.admit(self.f.request(submission_id="new-measurement"))
        with self.assertRaisesRegex(ValueError, "new measurement interval"):
            self.f.start(measurement)

    def test_fresh_control_acquisition_fenced_but_revocation_can_be_staged(self):
        measurement = self.f.admit()
        journal = self.f.control(measurement, True, stage=False, result=False)
        self.force_fence()
        assignment = measurement["assignments"][0]["assignment_id"]
        with self.assertRaisesRegex(ValueError, "new control acquisition"):
            stage_control_change(self.store, assignment, adapter_journal_id=journal, coordinator_id="coordinator")
        revoke = self.f.control(measurement, False, stage=False, result=False)
        result = stage_control_change(self.store, assignment, adapter_journal_id=revoke, coordinator_id="coordinator")
        self.assertEqual(result["pending_journal_id"], revoke)

    def test_score_new_admission_fenced_and_unchanged_report_read_remains_available(self):
        self.end()
        before = trigger_report(self.store, self.run, at=20)
        journal = accept_request(self.store, channel="service", scope_id=self.f.procedure, actor_run_id=self.f.procedure,
            evaluation_run_id=self.run, request_id="late-score", method="score", params={"measurement_ids": []}, at=21)["journal_id"]
        with self.assertRaisesRegex(ValueError, "activity has not ended"):
            admit_score(self.store, journal, resolve_sources=lambda *args: self.fail("must not resolve sources"), at=22)
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        self.assertEqual(trigger_report(self.store, self.run, at=22), before)
        self.assertIsNone(read_evaluation(self.store, self.run)["sealed_at"])

    def test_late_actor_and_execution_observations_do_not_reopen_saved_activity_end(self):
        self.end()
        sealed = seal_evaluation(self.store, self.run, at=25)
        self.assertEqual(self.l.procedure_end(at=30)["activity_ended_at"], 15)
        self.assertEqual(read_evaluation(self.store, self.run)["activity_ended_at"], 20)
        self.assertEqual(read_evaluation(self.store, self.run)["sealed_at"], sealed["sealed_at"])


class CallLifecycleGuardTests(unittest.TestCase):
    def test_existing_call_retry_and_new_rejected_submission_after_fence(self):
        import test_evaluation_calls as fixture

        f = fixture.EvaluationCallsTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        call = f.bind(f.call())
        proofs = f.proofs(call)
        with database(f.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET activity_ended_at=20 WHERE id=?", (f.run,))
        self.assertEqual(f.call(), call)
        refused = f.prepare(call, proofs)
        self.assertEqual(refused["state"]["status"], "rejected")
        self.assertIsNone(refused["adapter_journal_id"])
        new = f.call(f.submission(submission_id="new-after-end"), at=21)
        self.assertEqual(new["state"]["status"], "rejected")
        self.assertIsNone(new["adapter_journal_id"])


if __name__ == "__main__":
    unittest.main()
