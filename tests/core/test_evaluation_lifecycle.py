"""Real ledger closure, replay, uncertainty and separate seal observations."""

from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from unittest.mock import patch

import test_evaluation_measurements as fixture
from optpilot._evaluation_budget_reservations import (
    reject_budget_preparation, reserve_execution_budget, settle_execution_budget, stage_budget_submission,
)
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import add_execution_links, prepare_execution, record_execution_use, update_execution
from optpilot._evaluation_lifecycle import (
    _runner_close_blockers, begin_candidate_close, evaluation_close_blockers, finish_candidate_close,
    record_evaluation_activity_end, request_candidate_close, seal_evaluation,
)
from optpilot._evaluation_records import close_connection
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict
from optpilot._experiment_store import database, encode
from optpilot.evaluation_ledger import read_actor, read_candidate_run, read_evaluation, record_actor_state


_BACKEND = {"backend_id": "backend", "config_schema": True, "input_schema": True, "request_schema": True,
            "result_schema": True, "tools": {}, "meters": {}}
_READY = {"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}}


class EvaluationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.EvaluationMeasurementTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.run = self.f.store, self.f.run
        self.counter = 0

    def close_request(self, *, at=7, actor=None, candidate=None, method="close_candidate"):
        self.counter += 1
        return accept_request(self.store, channel="service", scope_id=actor or self.f.procedure,
            actor_run_id=actor or self.f.procedure, evaluation_run_id=self.run,
            request_id=f"close-service-{self.counter}", method=method,
            params={"candidate_run_id": candidate or self.f.candidate_run}, at=at)["journal_id"]

    def execution(self, *, identity="procedure-execution", actor=None, at=3):
        links = [{"kind": "evaluation_run", "id": self.run}]
        if actor is not False:
            links.append({"kind": "program_run", "id": actor or self.f.procedure})
        return prepare_execution(self.store, submission_id=identity,
            backend_binding={"adapter": self.f.fixture.program, "config": None, "credentials": {}},
            backend_description=_BACKEND, input=None, prepared=_READY,
            links=links, execution_id=identity, at=at)

    def hold(self, identity, *, run=None):
        return reserve_execution_budget(self.store, run or self.run, reservation_id=identity, submission_id=identity,
                                        backend_description=_BACKEND, input=None, prepared=_READY, at=3)

    def execution_end(self, *, identity="procedure-execution", result=True, uncertain=False, at=15):
        kwargs = {"result": {"status": "available", "value": None, "usage": [], "issues": []}} if result else {}
        return update_execution(self.store, identity,
            state={"status": "succeeded", "uncertainty": uncertain, "native": {"exit": 0}}, at=at, **kwargs)

    def procedure_end(self, *, result=True, at=15):
        self.execution()
        self.execution_end(result=result, at=at)
        return record_actor_state(self.store, self.f.procedure,
            {"status": "succeeded", "uncertainty": False, "execution_ids": ["procedure-execution"], "candidates": None}, at=at)

    def disconnect(self, *, terminate=False, at=18):
        journal = self.f.fixture.request("close", {"connection_id": "connection", "action": "terminate" if terminate else "disconnect"},
            {"disconnected": True, "terminated": terminate}, connection="connection", run=self.run, at=at)
        return close_connection(self.store, close_journal_id=journal, coordinator_id="coordinator", at=at + 0.2)

    def cleanup(self, *, result=True):
        begin_candidate_close(self.store, self.f.candidate_run, at=13)
        finish_candidate_close(self.store, self.f.candidate_run, at=14)
        self.procedure_end(result=result)
        self.disconnect()

    def test_runner_returns_known_actor_blocker_without_scanning_historical_executions(self):
        for index in range(20):
            self.execution(identity=f"historical-{index}", actor=False)
        with patch("optpilot._evaluation_lifecycle._blockers", side_effect=AssertionError("full audit")), \
             patch("optpilot._evaluation_lifecycle._read_execution", side_effect=AssertionError("historical execution")):
            first = _runner_close_blockers(self.store, self.run)
            self.assertEqual(_runner_close_blockers(self.store, self.run), first)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["path"].startswith("actors/"))
        complete = evaluation_close_blockers(self.store, self.run)
        self.assertIn(first[0], complete)
        self.assertTrue({f"executions/historical-{index}" for index in range(20)} <=
                        {item["path"] for item in complete})
        self.assertGreater(len(complete), len(first))
        self.assertIsNone(read_evaluation(self.store, self.run)["activity_ended_at"])
        self.assertIsNone(read_evaluation(self.store, self.run)["sealed_at"])

    def test_runner_rechecks_terminal_actor_execution_activity_uncertainty_and_link(self):
        self.cleanup()
        with database(self.store) as db:
            original = dict(db.execute("SELECT state_json,links_json FROM evaluation_executions WHERE execution_id='procedure-execution'").fetchone())
        for label in ("running", "uncertain", "unlinked"):
            with self.subTest(label=label):
                state, links = json.loads(original["state_json"]), json.loads(original["links_json"])
                if label == "running":
                    state["status"] = "running"
                elif label == "uncertain":
                    state["uncertainty"] = True
                else:
                    links = [item for item in links if item["kind"] != "program_run"]
                # Simulate recovery with stale terminal actor metadata; the
                # current execution fact/link must still prevent a false clear.
                with database(self.store) as db:
                    db.execute("UPDATE evaluation_executions SET state_json=?,links_json=? WHERE execution_id='procedure-execution'",
                               (encode(state), encode(links)))
                    db.commit()
                blocker = _runner_close_blockers(self.store, self.run)
                self.assertEqual([item["path"] for item in blocker], ["actors/" + self.f.procedure])
                with self.assertRaisesRegex(ValueError, "not confirmed ended"):
                    record_evaluation_activity_end(self.store, self.run, at=20)
                self.assertIsNone(read_evaluation(self.store, self.run)["sealed_at"])
        with database(self.store) as db:
            db.execute("UPDATE evaluation_executions SET state_json=?,links_json=? WHERE execution_id='procedure-execution'",
                       (original["state_json"], original["links_json"]))
            db.commit()
        self.assertEqual(_runner_close_blockers(self.store, self.run), [])

    def test_runner_full_audit_resumes_after_actors_end_and_retains_pending_results(self):
        self.execution(identity="independent-work", actor=False)
        self.cleanup(result=False)
        complete = evaluation_close_blockers(self.store, self.run)
        self.assertEqual(_runner_close_blockers(self.store, self.run), complete)
        self.assertTrue({"executions/independent-work", "executions/procedure-execution"} <=
                        {item["path"] for item in complete})
        with self.assertRaisesRegex(ValueError, "independent-work"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        self.execution_end(identity="independent-work", at=21)
        record_evaluation_activity_end(self.store, self.run, at=22)
        with self.assertRaisesRegex(ValueError, "result acquisition"):
            seal_evaluation(self.store, self.run, at=23)

    def test_runner_full_audit_still_validates_history_and_lifecycle_rechecks_after_clear(self):
        self.execution(identity="history", actor=False)
        self.execution_end(identity="history", at=14)
        self.cleanup()
        self.assertEqual(_runner_close_blockers(self.store, self.run), [])
        with database(self.store) as db:
            digest = db.execute("SELECT request_digest FROM evaluation_executions WHERE execution_id='history'").fetchone()[0]
            db.execute("UPDATE evaluation_executions SET request_digest='corrupted' WHERE execution_id='history'")
            db.commit()
        for query in (_runner_close_blockers, evaluation_close_blockers):
            with self.subTest(query=query.__name__), self.assertRaisesRegex(ValueError, "digest mismatch"):
                query(self.store, self.run)
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        with database(self.store) as db:
            db.execute("UPDATE evaluation_executions SET request_digest=? WHERE execution_id='history'", (digest,))
            db.commit()
        record_evaluation_activity_end(self.store, self.run, at=20)
        self.assertEqual(_runner_close_blockers(self.store, self.run), [])
        self.execution_end(identity="history", uncertain=True, at=21)
        with self.assertRaisesRegex(ValueError, "history.*uncertain"):
            seal_evaluation(self.store, self.run, at=22)
        self.assertIsNone(read_evaluation(self.store, self.run)["sealed_at"])

    def test_runner_gate_rejects_unknown_evaluation(self):
        with self.assertRaises(ValueError):
            _runner_close_blockers(self.store, "unknown")

    def test_close_ack_and_actual_closure_are_distinct_and_replay_original_id(self):
        journal = self.close_request()
        requested = request_candidate_close(self.store, journal, at=8)
        self.assertEqual(requested["close_requested_at"], 8)
        self.assertIsNone(requested["closed_at"])
        self.assertEqual(lookup_request(self.store, journal)["terminal"], {"outcome": "ok", "value": None})
        actor = next(iter(requested["bindings"].values()))
        self.assertIsNone(read_actor(self.store, actor)["state"])
        closed = finish_candidate_close(self.store, self.f.candidate_run, at=9)
        self.assertEqual(closed["closed_at"], 9)
        self.assertEqual(read_actor(self.store, actor)["activity_ended_at"], 9)
        self.assertIsNone(read_actor(self.store, actor)["state"])
        self.assertEqual(request_candidate_close(self.store, journal, at=0), closed)
        self.assertEqual(finish_candidate_close(self.store, self.f.candidate_run, at=0), closed)
        save_request_progress(self.store, journal, {"other": 1})
        self.assertEqual(lookup_request(self.store, journal)["progress"]["candidate_close"], {"candidate_run_id": closed["id"]})
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal, {"candidate_close": {"candidate_run_id": "other"}})

    def test_parallel_close_requests_preserve_first_observation_and_each_reply(self):
        journals = [self.close_request() for _ in range(3)]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda identity: request_candidate_close(self.store, identity, at=8), journals))
        self.assertTrue(all(row == results[0] for row in results))
        for identity in journals:
            self.assertEqual(lookup_request(self.store, identity)["terminal"], {"outcome": "ok", "value": None})

    def test_wrong_actor_and_terminal_identity_conflict_do_not_request_closure(self):
        actor = next(iter(read_candidate_run(self.store, self.f.candidate_run)["bindings"].values()))
        with self.assertRaisesRegex(ValueError, "matching role"):
            self.close_request(actor=actor)
        journal = self.close_request()
        reconcile_request(self.store, journal, {"outcome": "rejected", "error": {"code": "denied", "message": "no", "details": None}}, at=8)
        with self.assertRaises(IdentityConflict) as caught:
            request_candidate_close(self.store, journal, at=9)
        self.assertTrue(caught.exception.issue_id)
        self.assertIsNone(read_candidate_run(self.store, self.f.candidate_run)["close_requested_at"])
        with database(self.store) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM evaluation_evidence_issues WHERE issue_id=?", (caught.exception.issue_id,)).fetchone())

    def test_new_close_after_procedure_end_requires_executor_cleanup(self):
        self.procedure_end()
        journal = self.close_request(at=16)
        with self.assertRaisesRegex(ValueError, "active admitted procedure"):
            request_candidate_close(self.store, journal, at=16)
        self.assertIsNone(read_candidate_run(self.store, self.f.candidate_run)["close_requested_at"])
        self.assertEqual(begin_candidate_close(self.store, self.f.candidate_run, at=16)["close_requested_at"], 16)

    def test_running_context_and_pending_revoke_prevent_closure(self):
        measurement = self.f.running()
        begin_candidate_close(self.store, self.f.candidate_run, at=10)
        with self.assertRaisesRegex(ValueError, "admitting context"):
            finish_candidate_close(self.store, self.f.candidate_run, at=10)
        self.f.close(measurement)
        with self.assertRaisesRegex(ValueError, "revocation"):
            finish_candidate_close(self.store, self.f.candidate_run, at=11)
        journal = self.f.control(measurement, False, result=False)
        with self.assertRaisesRegex(ValueError, "revocation"):
            finish_candidate_close(self.store, self.f.candidate_run, at=12)
        params = lookup_request(self.store, journal)["params"]
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {
            "assignment_id": params["assignment_id"], "revision": params["expected_revision"] + 1,
            "active": False, "boundary": fixture.boundary(0, 12, None)}}, at=12)
        self.f.confirm(journal)
        with self.assertRaisesRegex(ValueError, "precede"):
            finish_candidate_close(self.store, self.f.candidate_run, at=11)
        self.assertEqual(finish_candidate_close(self.store, self.f.candidate_run, at=13)["closed_at"], 13)

    def test_closure_stops_future_measurement_but_does_not_finish_existing_one(self):
        measurement = self.f.running()
        self.f.close(measurement)
        self.f.confirm(self.f.control(measurement, False))
        begin_candidate_close(self.store, self.f.candidate_run, at=12)
        finish_candidate_close(self.store, self.f.candidate_run, at=13)
        self.assertTrue(any("Measurement is not terminal" in x["message"] for x in evaluation_close_blockers(self.store, self.run)))
        with self.assertRaisesRegex(ValueError, "closing or closed"):
            self.f.admit(self.f.request(submission_id="new"))
        self.f.finish(measurement, at=14, boundary=fixture.boundary(0, 14, None))

    def test_procedure_exit_alone_does_not_end_or_seal_evaluation(self):
        self.procedure_end()
        with self.assertRaisesRegex(ValueError, "Candidate closure"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        run = read_evaluation(self.store, self.run)
        self.assertIsNone(run["activity_ended_at"])
        self.assertIsNone(run["sealed_at"])

    def test_activity_observation_and_seal_are_separate_write_once_facts(self):
        self.cleanup()
        self.assertEqual(evaluation_close_blockers(self.store, self.run), [])
        with self.assertRaisesRegex(ValueError, "activity end"):
            seal_evaluation(self.store, self.run, at=20)
        ended = record_evaluation_activity_end(self.store, self.run, at=20)
        self.assertEqual(ended["activity_ended_at"], 20)
        self.assertIsNone(ended["sealed_at"])
        self.assertEqual(record_evaluation_activity_end(self.store, self.run, at=0), ended)
        with self.assertRaisesRegex(ValueError, "precede"):
            seal_evaluation(self.store, self.run, at=19)
        sealed = seal_evaluation(self.store, self.run, at=25)
        self.assertEqual((sealed["activity_ended_at"], sealed["sealed_at"]), (20, 25))
        self.assertEqual(seal_evaluation(self.store, self.run, at=0), sealed)

    def test_pending_result_does_not_fabricate_activity_but_blocks_seal(self):
        self.cleanup(result=False)
        ended = record_evaluation_activity_end(self.store, self.run, at=20)
        self.assertEqual(ended["activity_ended_at"], 20)
        with self.assertRaisesRegex(ValueError, "result acquisition"):
            seal_evaluation(self.store, self.run, at=21)
        update_execution(self.store, "procedure-execution", result={"status": "incomplete", "issues": ["truncated"], "usage": []}, at=22)
        sealed = seal_evaluation(self.store, self.run, at=23)
        self.assertEqual(sealed["activity_ended_at"], 20)

    def test_unsubmitted_reservation_blocks_end_until_preparation_is_confirmed_rejected(self):
        other = self.f.fixture.launch("other-reservation-run", self.f.evaluation)
        self.hold("other-hold", run=other)
        self.hold("unsubmitted")
        self.cleanup()

        with self.assertRaisesRegex(ValueError, "budget_reservations/unsubmitted.*preparation is unresolved"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        self.assertEqual([item["path"] for item in evaluation_close_blockers(self.store, self.run)],
                         ["budget_reservations/unsubmitted"])

        reject_budget_preparation(self.store, "unsubmitted",
            prepared={"ready": False, "issues": ["unsupported"], "estimates": {}, "versions": []}, at=21)
        self.assertEqual(evaluation_close_blockers(self.store, self.run), [])
        record_evaluation_activity_end(self.store, self.run, at=22)
        self.assertEqual(seal_evaluation(self.store, self.run, at=23)["sealed_at"], 23)

    def test_terminal_reserved_execution_can_end_activity_but_must_settle_before_seal(self):
        self.hold("reserved-execution")
        execution = self.execution(identity="reserved-execution", actor=False, at=4)["execution_id"]
        stage_budget_submission(self.store, "reserved-execution", execution_id=execution, applied_limits=[], at=5)
        self.execution_end(identity=execution, at=16)
        self.cleanup()

        self.assertEqual(record_evaluation_activity_end(self.store, self.run, at=20)["activity_ended_at"], 20)
        with self.assertRaisesRegex(ValueError, "budget_reservations/reserved-execution.*final metering"):
            seal_evaluation(self.store, self.run, at=21)

        settle_execution_budget(self.store, "reserved-execution", final_cost_ids=[],
                                metering_evidence={"complete": True, "execution_id": execution}, at=23)
        with self.assertRaisesRegex(ValueError, "precede"):
            seal_evaluation(self.store, self.run, at=22)
        sealed = seal_evaluation(self.store, self.run, at=24)
        self.assertEqual((sealed["activity_ended_at"], sealed["sealed_at"]), (20, 24))

    def test_recorded_open_execution_use_blocks_end_without_requiring_use_for_other_links(self):
        measurement = self.f.running()
        self.f.close(measurement)
        self.f.confirm(self.f.control(measurement, False))
        self.f.finish(measurement, at=13, boundary=fixture.boundary(0, 13, None))
        self.cleanup()
        add_execution_links(self.store, "procedure-execution", [{"kind": "measurement", "id": measurement["measurement_id"]}], at=19)
        # A RecordLink alone does not manufacture a usage interval or blocker.
        self.assertEqual(evaluation_close_blockers(self.store, self.run), [])
        start = fixture.boundary(0, 19, None)
        record_execution_use(self.store, measurement["measurement_id"], "procedure-execution", start=start,
                             coordinator_id="coordinator", at=20)
        with self.assertRaisesRegex(ValueError, "Recorded execution use remains open"):
            record_evaluation_activity_end(self.store, self.run, at=21)
        record_execution_use(self.store, measurement["measurement_id"], "procedure-execution", start=start,
                             end=fixture.boundary(0, 22, None), coordinator_id="coordinator", at=23)
        record_evaluation_activity_end(self.store, self.run, at=24)
        self.assertEqual(seal_evaluation(self.store, self.run, at=25)["sealed_at"], 25)

    def test_later_execution_uncertainty_is_rechecked_before_seal(self):
        self.cleanup()
        record_evaluation_activity_end(self.store, self.run, at=20)
        self.execution_end(uncertain=True, at=21)
        with self.assertRaisesRegex(ValueError, "uncertain|not confirmed ended"):
            seal_evaluation(self.store, self.run, at=22)
        self.assertIsNone(read_evaluation(self.store, self.run)["sealed_at"])

    def test_independent_physical_work_blocks_end_without_blocking_candidate_close(self):
        self.execution(identity="physical-work", actor=False, at=3)
        self.cleanup()
        self.assertIsNotNone(read_candidate_run(self.store, self.f.candidate_run)["closed_at"])
        with self.assertRaisesRegex(ValueError, "physical-work"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        self.execution_end(identity="physical-work", at=21)
        self.assertIsNotNone(record_evaluation_activity_end(self.store, self.run, at=22)["activity_ended_at"])

    def test_unfinished_calculation_and_pending_poll_prevent_end(self):
        computation = admit_computation(self.store, self.run, purpose="permissions", owner_version=self.f.evaluation,
            function_pointer="/spec/permissions", cause_key="unfinished", input={}, resolution={})
        self.cleanup()
        with self.assertRaisesRegex(ValueError, "computations/"):
            record_evaluation_activity_end(self.store, self.run, at=20)
        finish_computation(self.store, computation["computation_id"], error="cancelled before execution", at=21)
        journal = self.f.fixture.poll([], run=self.run, at=17)
        with self.assertRaisesRegex(ValueError, "not been applied"):
            record_evaluation_activity_end(self.store, self.run, at=23)
        self.f.fixture.ingest(journal, at=24)
        record_evaluation_activity_end(self.store, self.run, at=25)

    def test_unknown_effect_failure_remains_unsealed_and_preserves_method_fact(self):
        self.cleanup()
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="lost-cancel",
            evaluation_run_id=self.run, environment_version=self.f.fixture.environment, connection_id="connection",
            method="cancel_call", params={"connection_id": "connection", "call_id": "physical"}, at=19)["journal_id"]
        reconcile_request(self.store, journal, {"outcome": "failed", "error": {"code": "lost", "message": "lost", "details": None}}, at=20)
        with self.assertRaisesRegex(ValueError, "does not confirm"):
            record_evaluation_activity_end(self.store, self.run, at=21)
        self.assertEqual(lookup_request(self.store, journal)["terminal"]["outcome"], "failed")

    def test_failed_connect_termination_needs_actual_termination_despite_disconnect(self):
        self.cleanup()
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="lost-terminate",
            evaluation_run_id=self.run, environment_version=self.f.fixture.environment, connection_id="connection",
            method="close", params={"connection_id": "connection", "action": "terminate"}, at=19)["journal_id"]
        reconcile_request(self.store, journal, {"outcome": "failed", "error": {
            "code": "lost", "message": "termination acknowledgement lost", "details": None}}, at=20)
        with self.assertRaisesRegex(ValueError, "Requested system termination"):
            record_evaluation_activity_end(self.store, self.run, at=21)
        self.assertIsNone(read_evaluation(self.store, self.run)["activity_ended_at"])
        self.disconnect(terminate=True, at=22)
        record_evaluation_activity_end(self.store, self.run, at=23)
        self.assertEqual(seal_evaluation(self.store, self.run, at=24)["sealed_at"], 24)
        self.assertEqual(lookup_request(self.store, journal)["terminal"]["outcome"], "failed")

    def test_owned_create_requires_termination_not_just_disconnection(self):
        records = self.f.fixture
        environment = records.save_environment("owned-system-env", mode="create")
        evaluation = records.save_evaluation("owned-system-eval", environment)
        self.run = records.launch("owned-system-run", evaluation)
        self.f.run = self.run
        self.f.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        records.open("owned", system="independent", run=self.run, environment=environment, mode="create")
        self.procedure_end()
        for index, terminated in enumerate((False, True)):
            journal = records.request("close", {"connection_id": "owned", "action": "terminate" if terminated else "disconnect"},
                {"disconnected": True, "terminated": terminated}, connection="owned", run=self.run, environment=environment, at=16 + index)
            close_connection(self.store, close_journal_id=journal, coordinator_id="coordinator", at=16.5 + index)
            if not terminated:
                with self.assertRaisesRegex(ValueError, "created-system termination"):
                    record_evaluation_activity_end(self.store, self.run, at=17)
        record_evaluation_activity_end(self.store, self.run, at=20)
        self.assertIsNotNone(seal_evaluation(self.store, self.run, at=21)["sealed_at"])

    def test_gap_cannot_be_treated_as_only_missing_business_events(self):
        journal = self.f.fixture.poll([], run=self.run, gap=True, at=7)
        self.f.fixture.ingest(journal, at=8)
        self.cleanup()
        with self.assertRaisesRegex(ValueError, "control/effect completeness"):
            record_evaluation_activity_end(self.store, self.run, at=20)

    def test_pending_report_aggregate_requires_actual_completed_computation(self):
        from copy import deepcopy
        from optpilot._evaluation_results import finish_report, read_report

        document = deepcopy(self.f.evaluation_doc)
        document["spec"].update(instances=[], participants={}, assignments=[],
                                report={"aggregate": self.f.function, "schema": True})
        reference = self.f.save(document, "aggregate-lifecycle")
        self.run = self.f.fixture.launch("aggregate-run", reference)
        self.f.run = self.run
        self.f.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.procedure_end()
        with self.assertRaisesRegex(ValueError, "reports/1"):
            record_evaluation_activity_end(self.store, self.run, at=16)
        report = read_report(self.store, self.run, revision=1)
        computation = admit_computation(self.store, self.run, purpose="aggregate", owner_version=reference,
            function_pointer="/spec/report/aggregate", cause_key="report:1", input=report["rows"], resolution={})
        finish_computation(self.store, computation["computation_id"], output=None, at=17)
        finish_report(self.store, self.run, 1, {"rows": report["rows"], "aggregate": None},
                      computation_id=computation["computation_id"], at=18)
        record_evaluation_activity_end(self.store, self.run, at=19)
        self.assertEqual(seal_evaluation(self.store, self.run, at=20)["sealed_at"], 20)

    def test_late_ingestion_clock_prevents_backdated_activity_observation(self):
        journal = self.f.fixture.poll([], run=self.run, at=17)
        self.cleanup()
        self.f.fixture.ingest(journal, at=30)
        with self.assertRaisesRegex(ValueError, "precede"):
            record_evaluation_activity_end(self.store, self.run, at=25)
        self.assertEqual(record_evaluation_activity_end(self.store, self.run, at=31)["activity_ended_at"], 31)


class EvaluationCallLifecycleTests(unittest.TestCase):
    def setUp(self):
        import test_evaluation_call_updates as call_fixture

        self.f = call_fixture.EvaluationCallUpdatesTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store

    def close_candidate(self):
        from optpilot._evaluation_measurements import (
            confirm_control_change, request_measurement_close, stage_control_change,
        )

        f = self.f.fixture
        request_measurement_close(self.store, self.f.measurement["measurement_id"], "procedure", coordinator_id="coordinator", at=50)
        assignment = self.f.measurement["assignments"][0]
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="revoke",
            method="set_access", params={"connection_id": "connection", "assignment_id": assignment["assignment_id"],
                "expected_revision": 1, "active": False, "control": None},
            evaluation_run_id=f.run, environment_version=f.fixture.environment, connection_id="connection", at=51)["journal_id"]
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=journal, coordinator_id="coordinator")
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {"assignment_id": assignment["assignment_id"],
            "revision": 2, "active": False, "boundary": fixture.boundary(1, 52, None)}}, at=52)
        confirm_control_change(self.store, adapter_journal_id=journal, coordinator_id="coordinator", at=53)
        begin_candidate_close(self.store, f.candidate_run, at=54)
        return finish_candidate_close(self.store, f.candidate_run, at=55)

    def test_accepted_call_continues_after_candidate_closure_and_blocks_evaluation_end(self):
        journal = self.f.method(self.f.snapshot("running"), method="submit_call", request=self.f.call["adapter_journal_id"])
        self.f.apply(journal)
        self.assertEqual(self.close_candidate()["closed_at"], 55)
        self.assertTrue(any(item["path"] == "calls/" + self.f.call_id and "active or uncertain" in item["message"]
                            for item in evaluation_close_blockers(self.store, self.f.fixture.run)))
        self.f.clock = 60
        self.f.apply(self.f.method(self.f.snapshot("succeeded", result_status="available", result=2)))
        self.assertFalse(any(item["path"] == "calls/" + self.f.call_id for item in evaluation_close_blockers(self.store, self.f.fixture.run)))

    def test_failed_submit_method_can_be_settled_by_original_call_facts(self):
        journal = self.f.method(None, method="submit_call", request=self.f.call["adapter_journal_id"], outcome="failed")
        self.f.apply(journal)
        self.f.apply(self.f.method(self.f.snapshot("succeeded", result_status="available", result=2)))
        blockers = evaluation_close_blockers(self.store, self.f.fixture.run)
        self.assertFalse(any(item["path"] in ("requests/" + journal, "calls/" + self.f.call_id) for item in blockers))
        self.assertEqual(lookup_request(self.store, journal)["terminal"]["outcome"], "failed")


if __name__ == "__main__":
    unittest.main()
