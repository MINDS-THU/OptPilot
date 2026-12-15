"""Measurement ownership, write-once boundaries and confirmed control lifecycle."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_evaluation_records as records_fixture
from test_function_runtime import BackendDouble, raw_output
from optpilot._batch_services import BatchProcedureServices
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_measurements import (
    admit_measurement, bind_context_computation, confirm_control_change, finish_measurement,
    read_measurement, request_measurement_close, stage_control_change, start_measurement,
)
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._experiment_store import database, transaction
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, read_evaluation
from optpilot.procedure_services import ProcedureServiceGateway, procedure_service_resolution


document = records_fixture.document
boundary = records_fixture.boundary


class EvaluationMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = records_fixture.EvaluationRecordsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.function = {"source": self.fixture.source, "command": ["never-run"]}
        projection = {"sources": {}, "project": self.function, "schema": {"type": "null"}}
        self.task_doc = document("Task", {
            "environment_interface": self.fixture.interface, "parameters": {"type": "null"},
            "decisions": {"choose": {"operations": ["work"], "arguments_scope": self.function,
                                      "value_schema": {"type": "integer"}, "call_mode": "proactive",
                                      "observe": projection}},
            "context": projection, "score": {"sources": {}, "compute": self.function, "schema": True,
                                              "interpretation": {"objectives": {}, "constraints": []}},
        })
        self.task = self.save(self.task_doc, "task")
        self.instance_doc = document("TaskInstance", {"task": self.task, "parameters": None,
                                                      "background": {"prepare": [], "checks": [], "programs": {}}})
        self.instance = self.save(self.instance_doc, "instance")
        self.candidate_doc = document("Candidate", {"implementations": [{"task": self.task, "bindings": {
            "fixed": {"kind": "value", "decision": "choose", "value": 2,
                      "invoke": {"when": "on_start", "operation": "work"}},
        }}]})
        self.candidate = self.save(self.candidate_doc, "candidate")
        self.evaluation_doc = document("Evaluation", {
            "instances": [self.instance], "participants": {"participant": self.candidate},
            "assignments": [{"participant": "participant", "instances": [self.instance]}],
            "procedure": self.fixture.program, "procedure_options": None, "environments": {"lab": self.fixture.environment},
            "permissions": self.function, "trials": {}, "budget": {"limits": []}, "report": {},
        })
        self.evaluation = self.save(self.evaluation_doc, "measurement-evaluation")
        self.run = self.fixture.launch("measurement-run", self.evaluation)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.candidate_run = admit_candidate(self.store, self.run, "participant", self.candidate, self.task, at=3)["id"]
        self.fixture.open(run=self.run)
        self.count = 0

    def save(self, doc, name):
        return register_definition(self.store, doc, artifact_id=name)["ref"]

    def request(self, **changes):
        result = {"submission_id": "measurement-submission", "participant": "participant", "purpose": "final",
                  "candidate_run_id": self.candidate_run, "instance": self.instance, "connection_id": "connection"}
        result.update(changes)
        return result

    def journal(self, request=None, *, run=None, actor=None, at=5):
        self.count += 1
        return accept_request(self.store, channel="service", scope_id=actor or self.procedure,
            actor_run_id=actor or self.procedure, evaluation_run_id=run or self.run,
            request_id=f"measure-service-{self.count}", method="measure",
            params={"request": self.request() if request is None else request}, at=at)["journal_id"]

    def admit(self, request=None, **kwargs):
        journal = self.journal(request)
        return admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6, **kwargs)

    def control(self, measurement, active, *, expected=None, stage=True, result=True, outcome="ok", position=0,
                control=None, request_id=None, reported=None):
        current = read_measurement(self.store, measurement["measurement_id"])
        item = current["assignments"][0]
        accepted_at, terminal_at = (11.1, 11.2) if current["status"] == "closing" else (7, 8)
        self.count += 1
        params = {"connection_id": measurement["connection_id"], "assignment_id": item["assignment_id"],
                  "expected_revision": item["revision"] if expected is None else expected,
                  "active": active, "control": item["control"] if control is None else control}
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id=request_id or f"control-{self.count}",
            method="set_access", params=params, evaluation_run_id=self.run, environment_version=self.fixture.environment,
            connection_id=measurement["connection_id"], at=accepted_at)["journal_id"]
        if stage:
            stage_control_change(self.store, item["assignment_id"], adapter_journal_id=journal, coordinator_id="coordinator")
        if result:
            value = {"outcome": outcome}
            if outcome == "ok":
                value["value"] = {"assignment_id": item["assignment_id"], "revision": params["expected_revision"] + 1,
                                  "active": active, "boundary": reported or boundary(position, terminal_at, None)}
            else:
                value["error"] = {"code": "fixture", "message": "observed", "details": None}
            reconcile_request(self.store, journal, value, at=terminal_at)
        return journal

    def confirm(self, journal):
        request = lookup_request(self.store, journal)
        with database(self.store) as db:
            updated_at = db.execute("""SELECT m.updated_at FROM evaluation_measurements m
                JOIN evaluation_control_assignments a ON a.measurement_id=m.measurement_id WHERE a.assignment_id=?""",
                (request["params"]["assignment_id"],)).fetchone()[0]
        at = max(request["terminal_at"] or request["accepted_at"], updated_at) + 0.1
        return confirm_control_change(self.store, adapter_journal_id=journal, coordinator_id="coordinator", at=at)

    def start(self, measurement, **changes):
        args = {"coordinator_id": "coordinator", "boundary": boundary(0, 10, None), "at": 10}
        args.update(changes)
        return start_measurement(self.store, measurement["measurement_id"], **args)

    def close(self, measurement, reason="procedure"):
        return request_measurement_close(self.store, measurement["measurement_id"], reason,
                                          coordinator_id="coordinator", at=11)

    def finish(self, measurement, **changes):
        args = {"coordinator_id": "coordinator", "boundary": boundary(0, 12, None), "at": 12}
        args.update(changes)
        return finish_measurement(self.store, measurement["measurement_id"], **args)

    def running(self):
        measurement = self.admit()
        self.confirm(self.control(measurement, True))
        return self.start(measurement)

    def computation(self, measurement, *, owner=None, pointer="/spec/context/project", output=None,
                    start="saved", observed=None, sources=None, error=False, input_changes=None, finished_at=11):
        self.count += 1
        saved = read_measurement(self.store, measurement["measurement_id"])["start"]
        actual_start = saved if start == "saved" else start
        read_at = observed or saved or boundary(0, 9, None)
        context = {"measurement_id": measurement["measurement_id"], "measurement_start": actual_start,
                   "measurement_end": None, "read_at": read_at, "interval": {"start": read_at, "end": read_at}}
        value = {"sources": sources or {}, "context": context}
        value.update(input_changes or {})
        computation = admit_computation(self.store, self.run, purpose="context" if owner is None else "condition",
            owner_version=owner or self.task, function_pointer=pointer, cause_key=f"computation-{self.count}",
            input=value, resolution={})
        kwargs = {"error": "observed failure"} if error else {"output": output}
        return finish_computation(self.store, computation["computation_id"], at=finished_at, **kwargs)["computation_id"]

    def issue(self, identifier):
        with database(self.store) as db:
            row = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (identifier,)).fetchone()
            return {**dict(row), "evidence": read_json(db, row["evidence_blob"])}

    def test_admission_freezes_request_owner_and_managed_binding_assignment(self):
        request = self.request()
        journal = self.journal(request)
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)
        self.assertEqual(measurement["status"], "preparing")
        self.assertIsNone(measurement["start"])
        self.assertIsNone(measurement["end"])
        self.assertEqual(measurement["submission"], {"evaluation_run_id": self.run, "actor_run_id": self.procedure, "request": request})
        assignment = measurement["assignments"][0]
        self.assertEqual(assignment["source_key"], "candidate:fixed")
        self.assertEqual(assignment["revision"], 0)
        self.assertFalse(assignment["active"])
        self.assertIsNone(assignment["confirmed_boundary"])
        self.assertIsNone(assignment["control"])
        self.assertEqual(lookup_request(self.store, journal)["terminal"], {"outcome": "ok", "value": measurement["measurement_id"]})
        self.assertEqual(self.admit(), measurement)
        self.assertEqual(admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=99), measurement)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 0)

    def test_global_submission_conflict_precedes_bad_new_reference_and_preserves_original(self):
        measurement = self.admit()
        for changes in ({"instance": "not-a-version"}, {"control": {}}, {"purpose": "trial"}):
            with self.subTest(changes=changes), self.assertRaises(IdentityConflict) as error:
                self.admit(self.request(**changes))
            self.assertEqual(self.issue(error.exception.issue_id)["evidence"]["measurement_id"], measurement["measurement_id"])
            self.assertEqual(read_measurement(self.store, measurement["measurement_id"]), measurement)

    def test_deferred_reply_admission_and_retry_keep_one_measurement_and_assignment(self):
        journal = self.journal()
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                                        reply_when_admitted=False, at=6)
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        self.assertEqual(measurement["status"], "preparing")
        self.assertEqual(len(measurement["assignments"]), 1)
        unconfirmed = {"outcome": "unconfirmed", "error": {
            "code": "batch_pending", "message": "Original batch calls remain pending.", "details": None}}
        reconcile_request(self.store, journal, unconfirmed, at=7)
        for timestamp in (0, 20):
            self.assertEqual(admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                reply_when_admitted=False, at=timestamp), measurement)
        saved = lookup_request(self.store, journal)
        self.assertIsNone(saved["terminal"])
        self.assertEqual(saved["unconfirmed"], unconfirmed)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_control_assignments").fetchone()[0], 1)
        # Admission still refreshes the report even though no method reply is ready.
        from optpilot._evaluation_results import read_report

        report = read_report(self.store, self.run)
        self.assertEqual(report["rows"][0]["measurement_ids"], [measurement["measurement_id"]])

    def test_deferred_reply_accepts_later_handler_ack_and_does_not_rewrite_terminal(self):
        journal = self.journal()
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                                        reply_when_admitted=False, at=6)
        acknowledgement = {"outcome": "ok", "value": measurement["measurement_id"]}
        reconcile_request(self.store, journal, acknowledgement, at=12)
        original = lookup_request(self.store, journal)
        for timing in (False, True):
            self.assertEqual(admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                reply_when_admitted=timing, at=0), measurement)
            self.assertEqual(lookup_request(self.store, journal), original)

    def test_deferred_admission_preserves_actual_failed_handler_reply(self):
        journal = self.journal()
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                                        reply_when_admitted=False, at=6)
        failure = {"outcome": "failed", "error": {"code": "context_failed", "message": "Actual context failed.", "details": None}}
        reconcile_request(self.store, journal, failure, at=8)
        self.assertEqual(admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
            reply_when_admitted=False, at=9), measurement)
        self.assertEqual(lookup_request(self.store, journal)["terminal"], failure)

    def test_reply_timing_flag_requires_strict_boolean_before_any_admission(self):
        journal = self.journal()
        for invalid in (None, 0, 1, "false", [], {}):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "must be a boolean"):
                admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator",
                                  reply_when_admitted=invalid, at=6)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)
        self.assertEqual(lookup_request(self.store, journal)["terminal"], {"outcome": "ok", "value": measurement["measurement_id"]})

    def test_same_submission_concurrency_allocates_one_measurement_and_one_assignment(self):
        journals = [self.journal() for _ in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda journal: admit_measurement(self.store, service_journal_id=journal,
                                                                     coordinator_id="coordinator", at=6), journals))
        self.assertTrue(all(item == results[0] for item in results))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_control_assignments").fetchone()[0], 1)

    def test_invalid_controls_and_omitted_null_are_checked_before_admission(self):
        with self.assertRaisesRegex(ValueError, "unknown source"):
            self.admit(self.request(control={"candidate:other": None}))
        with self.assertRaisesRegex(ValueError, "control.candidate:fixed"):
            self.admit(self.request(control={"candidate:fixed": 2}))
        with database(self.store) as db, transaction(db):
            description = deepcopy(self.fixture.description)
            description["control_schema"] = {"type": "integer"}
            db.execute("UPDATE evaluation_connections SET adapter_description_json=?", (json.dumps(description),))
        with self.assertRaisesRegex(ValueError, "control.candidate:fixed"):
            self.admit()
        measurement = self.admit(self.request(control={"candidate:fixed": 2}))
        self.assertEqual(measurement["assignments"][0]["control"], 2)

    def test_membership_final_assignment_and_candidate_task_ownership(self):
        other = self.save(self.instance_doc, "outside-instance")
        with self.assertRaisesRegex(ValueError, "not a member"):
            self.admit(self.request(instance=other))
        with self.assertRaisesRegex(ValueError, "previously admitted"):
            self.admit(self.request(candidate_run_id="unknown"))
        with self.assertRaisesRegex(ValueError, "another Evaluation or participant"):
            self.admit(self.request(participant="other"))
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_candidate_runs SET close_requested_at=5 WHERE id=?", (self.candidate_run,))
        with self.assertRaisesRegex(ValueError, "closing or closed"):
            self.admit()
        self.assert_no_measurements()

    def assert_no_measurements(self):
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_control_assignments").fetchone()[0], 0)

    def test_final_requires_assignment_but_auxiliary_does_not(self):
        doc = deepcopy(self.evaluation_doc)
        doc["spec"]["assignments"] = []
        self.relaunch(doc)
        with self.assertRaisesRegex(ValueError, "does not correspond"):
            self.admit()
        self.assertEqual(self.admit(self.request(purpose="auxiliary"))["purpose"], "auxiliary")

    def relaunch(self, evaluation_doc, *, candidate=None, task=None, instance=None, description=None):
        evaluation = self.save(evaluation_doc, "revised-evaluation")
        self.run = self.fixture.launch("revised-run", evaluation)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.candidate = candidate or self.candidate
        self.task = task or self.task
        self.instance = instance or self.instance
        self.candidate_run = admit_candidate(self.store, self.run, "participant", self.candidate, self.task, at=3)["id"]
        self.fixture.open("revised-connection", run=self.run, description=description)
        original_request = self.request
        self.request = lambda **kwargs: original_request(**{"connection_id": "revised-connection", **kwargs})

    def test_expanded_suite_membership(self):
        suite = self.save(document("TaskSuite", {"name": "suite", "instances": [self.instance]}), "suite")
        doc = deepcopy(self.evaluation_doc)
        doc["spec"]["instances"] = [suite]
        self.relaunch(doc)
        self.assertEqual(self.admit()["task_instance"], self.instance)

    def test_connection_and_interface_ownership_and_subscriptions(self):
        self.fixture.open("foreign")
        with self.assertRaisesRegex(ValueError, "belong to this Evaluation"):
            self.admit(self.request(connection_id="foreign"))
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET disconnected_at=5 WHERE connection_id='connection'")
        with self.assertRaisesRegex(ValueError, "disconnected"):
            self.admit()
        self.assert_no_measurements()

    def test_trials_and_unknown_wire_fields_are_explicitly_rejected(self):
        for request in (self.request(purpose="trial", trial_submission_id="trial"),
                        self.request(purpose="trial"), self.request(trial_submission_id="trial"), self.request(extra=True)):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.admit(request)
        self.assert_no_measurements()

    def test_admission_sql_failure_rolls_back_measurement_assignments_and_terminal(self):
        journal = self.journal()
        with database(self.store) as db, transaction(db):
            db.execute("""CREATE TRIGGER fail_assignment BEFORE INSERT ON evaluation_control_assignments
                          BEGIN SELECT RAISE(ABORT, 'injected assignment failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)
        self.assert_no_measurements()
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        with database(self.store) as db, transaction(db):
            db.execute("DROP TRIGGER fail_assignment")
        self.assertEqual(admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)["status"], "preparing")

    def test_acquisition_is_pending_until_confirmed_and_old_receipt_does_not_reactivate(self):
        measurement = self.admit()
        journal = self.control(measurement, True, result=False)
        with self.assertRaisesRegex(ValueError, "confirmed active"):
            self.start(measurement)
        self.assertFalse(self.confirm(journal)["confirmed"])
        assignment = measurement["assignments"][0]
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {
            "assignment_id": assignment["assignment_id"], "revision": 1, "active": True, "boundary": boundary(0, 8, None)}}, at=8)
        acquired = self.confirm(journal)
        running = self.start(measurement)
        self.assertEqual(running["status"], "running")
        self.assertIsNone(running["context_computation_id"])
        self.close(measurement)
        revoke = self.control(measurement, False)
        self.confirm(revoke)
        self.assertEqual(self.confirm(journal), acquired)
        self.assertFalse(read_measurement(self.store, measurement["measurement_id"])["assignments"][0]["active"])
        finished = self.finish(measurement)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["end"], boundary(0, 12, None))
        self.assertEqual(self.finish(measurement), finished)
        self.assertEqual(self.close(measurement, "failed"), finished)

    def test_control_revision_conflict_and_competing_pending_changes(self):
        measurement = self.admit()
        first = self.control(measurement, True, result=False)
        second = self.control(measurement, True, stage=False, result=False)
        with self.assertRaisesRegex(IdentityConflict, "unresolved"):
            stage_control_change(self.store, measurement["assignments"][0]["assignment_id"], adapter_journal_id=second,
                                 coordinator_id="coordinator")
        reconcile_request(self.store, first, {"outcome": "ok", "value": {
            "assignment_id": measurement["assignments"][0]["assignment_id"], "revision": 9,
            "active": True, "boundary": boundary()}}, at=8)
        with self.assertRaises(IdentityConflict) as error:
            self.confirm(first)
        current = read_measurement(self.store, measurement["measurement_id"])["assignments"][0]
        self.assertEqual(current["revision"], 0)
        self.assertFalse(current["active"])
        self.assertEqual(current["pending_journal_id"], first)
        self.assertEqual(self.issue(error.exception.issue_id)["kind"], "measurement_identity_conflict")

    def test_control_rejection_releases_intent_without_inventing_acquisition(self):
        measurement = self.admit()
        rejected = self.control(measurement, True, outcome="rejected")
        receipt = self.confirm(rejected)
        self.assertEqual(receipt["outcome"], "rejected")
        self.assertFalse(receipt["active"])
        self.assertEqual(receipt["revision"], 0)
        self.confirm(self.control(measurement, True))
        self.assertEqual(self.start(measurement)["status"], "running")

    def test_unconfirmed_or_failed_revocation_never_seals(self):
        for outcome in ("unconfirmed", "failed"):
            with self.subTest(outcome=outcome):
                measurement = self.admit(self.request(submission_id="m-" + outcome))
                self.confirm(self.control(measurement, True))
                self.start(measurement)
                self.close(measurement)
                revoke = self.control(measurement, False, outcome=outcome)
                self.assertFalse(self.confirm(revoke)["confirmed"])
                with self.assertRaisesRegex(ValueError, "revocation is not confirmed"):
                    self.finish(measurement)
                current = read_measurement(self.store, measurement["measurement_id"])
                self.assertEqual(current["status"], "closing")
                self.assertTrue(current["assignments"][0]["active"])
                self.assertIsNone(current["end"])

    def test_failed_method_with_complete_confirmed_revocation_applies_facts_without_rewriting_failure(self):
        measurement = self.running()
        self.close(measurement, "failed")
        revoke = self.control(measurement, False, result=False)
        assignment = read_measurement(self.store, measurement["measurement_id"])["assignments"][0]
        result = {"outcome": "failed", "error": {"code": "cleanup_failed", "message": "cleanup failed after revocation", "details": None},
                  "value": {"assignment_id": assignment["assignment_id"], "revision": 2,
                            "active": False, "boundary": boundary(0, 11.2, None)}}
        reconcile_request(self.store, revoke, result, at=11.2)
        receipt = self.confirm(revoke)
        self.assertTrue(receipt["confirmed"])
        self.assertEqual(receipt["outcome"], "failed")
        self.assertFalse(receipt["active"])
        self.assertEqual(lookup_request(self.store, revoke)["terminal"], result)
        self.assertEqual(self.finish(measurement)["status"], "failed")
        self.assertEqual(self.confirm(revoke), receipt)

    def test_unconfirmed_method_full_value_does_not_auto_confirm_revocation(self):
        measurement = self.running()
        self.close(measurement)
        revoke = self.control(measurement, False, result=False)
        assignment = measurement["assignments"][0]
        result = {"outcome": "unconfirmed", "error": {"code": "pending", "message": "still reconciling", "details": None},
                  "value": {"assignment_id": assignment["assignment_id"], "revision": 2,
                            "active": False, "boundary": boundary(0, 11.2, None)}}
        reconcile_request(self.store, revoke, result, at=11.2)
        self.assertFalse(self.confirm(revoke)["confirmed"])
        with self.assertRaisesRegex(ValueError, "revocation is not confirmed"):
            self.finish(measurement)

    def test_start_end_and_context_are_write_once_and_backwards_boundary_is_rejected(self):
        measurement = self.running()
        self.assertEqual(self.start(measurement), measurement)
        with self.assertRaises(IdentityConflict):
            self.start(measurement, boundary=boundary(0, 11, None))
        with self.assertRaisesRegex(ValueError, "confirmed in this system"):
            self.start(measurement, boundary=boundary(1, 10, None))
        self.close(measurement)
        self.confirm(self.control(measurement, False))
        with self.assertRaisesRegex(ValueError, "precede.*boundary"):
            self.finish(measurement, boundary=boundary(0, 9, None))
        finished = self.finish(measurement)
        with self.assertRaises(IdentityConflict):
            self.finish(measurement, boundary=boundary(0, 13, None))
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"]), finished)

    def test_prestart_failure_or_unsupported_has_no_invented_interval(self):
        for reason in ("failed", "unsupported", "cancelled"):
            measurement = self.admit(self.request(submission_id="before-" + reason))
            self.close(measurement, reason)
            with self.assertRaisesRegex(ValueError, "never-started"):
                self.finish(measurement)
            finished = self.finish(measurement, boundary=None)
            self.assertEqual(finished["status"], reason)
            self.assertIsNone(finished["start"])
            self.assertIsNone(finished["end"])
        untouched = self.admit(self.request(submission_id="not-complete"))
        with self.assertRaisesRegex(ValueError, "before its interval starts"):
            self.close(untouched, "procedure")

    def test_pending_acquire_blocks_prestart_failure_until_confirmed_and_revoked(self):
        measurement = self.admit()
        acquire = self.control(measurement, True)
        self.close(measurement, "failed")
        with self.assertRaisesRegex(ValueError, "revocation is not confirmed"):
            self.finish(measurement, boundary=None)
        self.confirm(acquire)
        self.confirm(self.control(measurement, False))
        finished = self.finish(measurement, boundary=None)
        self.assertEqual(finished["status"], "failed")
        self.assertIsNone(finished["start"])

    def test_first_closing_reason_retained_and_mandated_failure_overrides_terminal_status(self):
        measurement = self.running()
        self.close(measurement, "cancelled")
        self.close(measurement, "procedure")
        failed = self.close(measurement, "failed")
        self.assertEqual(failed["closing_reason"], "cancelled")
        self.assertEqual(len(failed["issues"]), 1)
        self.assertEqual(self.close(measurement, "failed"), failed)
        evidence = self.issue(failed["issues"][0])
        self.assertEqual(evidence["kind"], "measurement_closing_failure")
        self.assertEqual(evidence["evidence"]["first_reason"], "cancelled")
        self.confirm(self.control(measurement, False))
        self.assertEqual(self.finish(measurement)["status"], "failed")

    def test_context_success_is_separate_and_failed_context_retains_start(self):
        measurement = self.running()
        failed = self.computation(measurement, error=True)
        with self.assertRaisesRegex(ValueError, "successful output"):
            bind_context_computation(self.store, measurement["measurement_id"], failed, coordinator_id="coordinator")
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"])["start"], measurement["start"])
        self.close(measurement, "failed")
        self.confirm(self.control(measurement, False))
        self.assertEqual(self.finish(measurement)["status"], "failed")

    def test_context_checks_identity_input_boundary_sources_and_business_schema(self):
        measurement = self.running()
        wrong_time = self.computation(measurement, observed=boundary(0, 9, None))
        wrong_schema = self.computation(measurement, output=7)
        wrong_sources = self.computation(measurement, sources={"unknown": {"available": True, "value": None}})
        wrong_owner = self.computation(measurement, pointer="/spec/score/compute")
        for identifier in (wrong_time, wrong_schema, wrong_sources, wrong_owner):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                bind_context_computation(self.store, measurement["measurement_id"], identifier, coordinator_id="coordinator")
        good = self.computation(measurement)
        bound = bind_context_computation(self.store, measurement["measurement_id"], good, coordinator_id="coordinator", at=11)
        self.assertEqual(bound["context_computation_id"], good)
        self.assertEqual(bind_context_computation(self.store, measurement["measurement_id"], good, coordinator_id="coordinator"), bound)
        with self.assertRaises(IdentityConflict):
            bind_context_computation(self.store, measurement["measurement_id"], wrong_schema, coordinator_id="coordinator")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 0)

    def test_receipt_cannot_be_forged_or_rewritten_by_progress_api(self):
        measurement = self.admit()
        journal = self.control(measurement, True, result=False)
        with self.assertRaisesRegex(ValueError, "reserved"):
            save_request_progress(self.store, journal, {"control_change": {"active": True}})
        item = measurement["assignments"][0]
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {
            "assignment_id": item["assignment_id"], "revision": 1, "active": True, "boundary": boundary()}}, at=8)
        self.confirm(journal)
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal, {"control_change": {"active": False}})

    def test_control_native_value_and_coordinator_cannot_change(self):
        measurement = self.admit()
        with self.assertRaisesRegex(ValueError, "original native control"):
            self.control(measurement, True, control=3)
        journal = self.control(measurement, True)
        with self.assertRaises(IdentityConflict):
            confirm_control_change(self.store, adapter_journal_id=journal, coordinator_id="intruder")
        self.confirm(journal)
        with self.assertRaises(IdentityConflict):
            self.start(measurement, coordinator_id="intruder")

    def test_global_submission_owner_cannot_move_to_another_evaluation(self):
        measurement = self.admit()
        other_run = self.fixture.launch("another-owner", self.evaluation)
        actor = read_evaluation(self.store, other_run)["procedure_run_id"]
        journal = self.journal(self.request(), run=other_run, actor=actor)
        with self.assertRaisesRegex(IdentityConflict, "owner/request") as error:
            admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)
        self.assertEqual(self.issue(error.exception.issue_id)["evaluation_run_id"], self.run)
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"]), measurement)
        terminal = lookup_request(self.store, journal)["terminal"]
        self.assertEqual(terminal["outcome"], "rejected")
        self.assertEqual(terminal["error"]["code"], "identity_conflict")

    @unittest.skipUnless(os.name == "posix", "Procedure gateway requires POSIX flock")
    def test_conflicting_measurement_reconciles_after_transient_failure_and_actor_exit(self):
        original = self.admit()
        for service_type in (BatchProcedureServices, InteractionProcedureServices):
            with self.subTest(service=service_type.__name__):
                run = service_type.__name__
                coordinator = SimpleNamespace(store=self.store, run_id=run, coordinator_id="coordinator",
                    environment_version=self.fixture.environment,
                    candidates=SimpleNamespace(background_resolutions=lambda *_: {}))
                services = {"measure": service_type(coordinator).definitions()["measure"]}
                backend = BackendDouble(self)
                backend.output = raw_output("true")
                resolution = procedure_service_resolution(self.store, services, evaluation_version=self.evaluation,
                                                           permission_backend=backend)
                runtime = document("RuntimeSettings", {"backends": {}, "participants": {}})
                allocate_evaluation(self.store, self.evaluation, runtime, run_id=run)
                actor = admit_evaluation(self.store, run, resolution={"procedure_services": resolution})["procedure_run_id"]
                gateway = ProcedureServiceGateway(self.store, run, services, backend)
                request = {"id": "same-id", "method": "measure", "params": {"request": self.request()}}
                with patch(service_type.__module__ + ".admit_measurement", side_effect=ConnectionError("lost reply")):
                    pending = gateway.dispatch(actor, request)
                self.assertEqual(pending["outcome"], "unconfirmed")
                with database(self.store) as db, transaction(db):
                    journal = db.execute("SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=?",
                                         (run,)).fetchone()[0]
                    db.execute("UPDATE evaluation_actors SET activity_ended_at=9999999999 WHERE run_id=?", (actor,))
                self.assertIsNone(lookup_request(self.store, journal)["terminal"])
                reply = gateway.dispatch(actor, request)
                self.assertEqual(reply["outcome"], "rejected", reply)
                self.assertEqual(reply["error"]["code"], "identity_conflict")
                self.assertEqual(lookup_request(self.store, journal)["terminal"], {k: v for k, v in reply.items() if k != "id"})
                self.assertEqual(gateway.dispatch(actor, request), reply)
                self.assertEqual(len(backend.effects), 1)
                self.assertEqual(read_measurement(self.store, original["measurement_id"]), original)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 1)
            issues = db.execute("SELECT evidence_blob FROM evaluation_evidence_issues WHERE kind='measurement_identity_conflict'").fetchall()
            self.assertEqual(len(issues), 2)
            self.assertEqual({read_json(db, row[0])["attempted"]["evaluation_run_id"] for row in issues},
                             {"BatchProcedureServices", "InteractionProcedureServices"})

    def test_empty_authored_participant_key_remains_valid(self):
        doc = deepcopy(self.evaluation_doc)
        doc["spec"]["participants"] = {"": self.candidate}
        doc["spec"]["assignments"][0]["participant"] = ""
        evaluation = self.save(doc, "empty-name-evaluation")
        self.run = self.fixture.launch("empty-name-run", evaluation)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        candidate_run = admit_candidate(self.store, self.run, "", self.candidate, self.task, at=3)["id"]
        self.fixture.open("empty-name-connection", run=self.run)
        result = self.admit(self.request(participant="", candidate_run_id=candidate_run, connection_id="empty-name-connection"))
        self.assertEqual(result["participant"], "")

    def test_new_service_retry_cannot_claim_reply_before_original_admission(self):
        measurement = self.admit()
        journal = self.journal(at=5)
        with self.assertRaisesRegex(ValueError, "precede the original measurement"):
            admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=5.5)
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"]), measurement)

    def test_distinct_interface_version_and_missing_event_subscription_are_rejected(self):
        interface = document("EnvironmentInterface", {"operations": {}, "events": {"sensor": {"schema": True}}})
        other_interface = self.save(interface, "another-interface")
        other_environment = self.fixture.save_environment("another-environment", interface=other_interface)
        doc = deepcopy(self.evaluation_doc)
        doc["spec"]["environments"]["other"] = other_environment
        self.relaunch(doc)
        self.fixture.open("other-interface-connection", environment=other_environment, run=self.run)
        with self.assertRaisesRegex(ValueError, "same EnvironmentInterface"):
            self.admit(self.request(connection_id="other-interface-connection"))
        # Both declarations are valid; the connection subscription is narrower
        # than this Task's explicitly declared score data requirement.
        task = deepcopy(self.task_doc)
        task["spec"]["score"]["sources"] = {"sensor": {"kind": "events", "name": "sensor", "take": "history", "window": "measurement"}}
        task_ref = self.save(task, "event-task")
        candidate = deepcopy(self.candidate_doc)
        candidate["spec"]["implementations"][0]["task"] = task_ref
        candidate_ref = self.save(candidate, "event-candidate")
        instance = deepcopy(self.instance_doc)
        instance["spec"]["task"] = task_ref
        instance_ref = self.save(instance, "event-instance")
        doc = deepcopy(self.evaluation_doc)
        doc["spec"].update(instances=[instance_ref], participants={"participant": candidate_ref},
                           assignments=[{"participant": "participant", "instances": [instance_ref]}])
        evaluation = self.save(doc, "event-evaluation")
        self.run = self.fixture.launch("event-run", evaluation)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.candidate_run = admit_candidate(self.store, self.run, "participant", candidate_ref, task_ref, at=3)["id"]
        self.instance = instance_ref
        journal = self.fixture.request("open", {"mode": "connect", "config": None, "initial": None, "events": []},
            {"system_id": "system", "connection_id": "no-events", "coordinator_id": "coordinator", "clock_mode": "external",
             "boundary": boundary()}, run=self.run)
        records_fixture.register_connection(self.store, open_journal_id=journal, adapter_description=self.fixture.description,
                                             resolution={}, at=4)
        with self.assertRaisesRegex(ValueError, "does not subscribe"):
            self.admit(self.request(connection_id="no-events"))

    def checked_instance(self, *, schedule=None):
        instance = deepcopy(self.instance_doc)
        check = {"sources": {}, "compute": self.function}
        if schedule is not None:
            check["schedule"] = schedule
        instance["spec"]["background"]["checks"] = [check]
        reference = self.save(instance, "checked-instance")
        doc = deepcopy(self.evaluation_doc)
        doc["spec"]["instances"] = [reference]
        doc["spec"]["assignments"][0]["instances"] = [reference]
        self.relaunch(doc, instance=reference)
        return reference

    def test_initial_condition_requires_true_owned_completed_computation_before_start(self):
        reference = self.checked_instance()
        measurement = self.admit()
        self.confirm(self.control(measurement, True))
        with self.assertRaisesRegex(ValueError, "Every initial ConditionCheck"):
            self.start(measurement)
        identifiers = [self.computation(measurement, owner=reference, pointer="/spec/background/checks/0/compute",
                        output=output, start=None, observed=boundary(0, 8, None), finished_at=finished)
                       for output, finished in ((False, 9), (True, 11), (True, 9))]
        with self.assertRaisesRegex(ValueError, "confirmed true"):
            self.start(measurement, condition_computation_ids=[identifiers[0]])
        with self.assertRaisesRegex(ValueError, "completion cannot follow"):
            self.start(measurement, condition_computation_ids=[identifiers[1]])
        running = self.start(measurement, condition_computation_ids=[identifiers[2]])
        self.assertEqual(running["condition_records"], [identifiers[2]])
        self.assertEqual(running["status"], "running")
        self.assertEqual(self.start(measurement, condition_computation_ids=[identifiers[2]]), running)

    def test_condition_system_clock_schedule_requires_exact_checkpoints(self):
        self.checked_instance(schedule={"every": {"clock": "system", "seconds": 1}})
        with self.assertRaisesRegex(ValueError, "exact provider checkpoints"):
            self.admit()
        self.assert_no_measurements()

    def test_condition_trigger_event_requires_connection_subscription(self):
        self.checked_instance(schedule={"on": [{"kind": "event", "name": "sensor"}]})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET events_json='[]' WHERE evaluation_run_id=?", (self.run,))
        with self.assertRaisesRegex(ValueError, "does not subscribe.*sensor"):
            self.admit()
        self.assert_no_measurements()

    def test_start_retains_failed_condition_history_and_replay_cannot_replace_proof(self):
        reference = self.checked_instance()
        measurement = self.admit()
        self.confirm(self.control(measurement, True))
        cut = boundary(0, 8, None)
        value = {"sources": {}, "context": {"measurement_id": measurement["measurement_id"],
                 "measurement_start": None, "measurement_end": None, "read_at": cut,
                 "interval": {"start": cut, "end": cut}}}
        identifiers = []
        for index, output in enumerate((False, True)):
            row = admit_computation(self.store, self.run, purpose="initial_check", owner_version=reference,
                function_pointer="/spec/background/checks/0/compute", cause_key=f"retained-check-{index}",
                input=value, resolution={}, source_measurement_id=measurement["measurement_id"])
            finish_computation(self.store, row["computation_id"], output=output, at=9)
            identifiers.append(row["computation_id"])
        running = self.start(measurement, condition_computation_ids=[identifiers[1]])
        self.assertEqual(running["condition_records"], identifiers)
        self.assertEqual(self.start(measurement, condition_computation_ids=[identifiers[1]]), running)
        with self.assertRaisesRegex(ValueError, "confirmed true"):
            self.start(measurement, condition_computation_ids=[identifiers[0]])
        replacement = self.computation(measurement, owner=reference, pointer="/spec/background/checks/0/compute",
                                       output=True, start=None, observed=cut, finished_at=9)
        with self.assertRaises(IdentityConflict):
            self.start(measurement, condition_computation_ids=[replacement])
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"]), running)

    def test_zero_message_wall_clock_order_cannot_bypass_acquisition_or_revocation(self):
        measurement = self.admit()
        acquire = self.control(measurement, True, reported=boundary(0, 20, None))
        confirm_control_change(self.store, adapter_journal_id=acquire, coordinator_id="coordinator", at=21)
        with self.assertRaisesRegex(ValueError, "acquisition.*precede"):
            self.start(measurement, boundary=boundary(0, 15, None), at=22)
        self.start(measurement, boundary=boundary(0, 22, None), at=22)
        request_measurement_close(self.store, measurement["measurement_id"], "procedure", coordinator_id="coordinator", at=23)
        revoke = self.control(measurement, False, reported=boundary(0, 30, None))
        confirm_control_change(self.store, adapter_journal_id=revoke, coordinator_id="coordinator", at=31)
        with self.assertRaisesRegex(ValueError, "revocation.*precede"):
            self.finish(measurement, boundary=boundary(0, 25, None), at=32)
        self.assertEqual(self.finish(measurement, boundary=boundary(0, 32, None), at=32)["status"], "completed")

    def test_future_boundaries_and_computations_cannot_be_attached_early(self):
        measurement = self.admit()
        acquire = self.control(measurement, True, reported=boundary(0, 20, None))
        with self.assertRaisesRegex(ValueError, "later than.*confirmation"):
            self.confirm(acquire)
        confirm_control_change(self.store, adapter_journal_id=acquire, coordinator_id="coordinator", at=20)
        with self.assertRaisesRegex(ValueError, "prerequisite facts"):
            self.start(measurement, boundary=boundary(0, 20, None), at=19)
        self.start(measurement, boundary=boundary(0, 21, None), at=21)
        too_early = self.computation(measurement, finished_at=20)
        with self.assertRaisesRegex(ValueError, "before its input read_at"):
            bind_context_computation(self.store, measurement["measurement_id"], too_early, coordinator_id="coordinator", at=22)
        correct = self.computation(measurement, finished_at=23)
        with self.assertRaisesRegex(ValueError, "precede the computation"):
            bind_context_computation(self.store, measurement["measurement_id"], correct, coordinator_id="coordinator", at=22)
        bind_context_computation(self.store, measurement["measurement_id"], correct, coordinator_id="coordinator", at=23)

    def test_control_confirmation_sql_failure_rolls_back_revision_and_receipt(self):
        measurement = self.admit()
        journal = self.control(measurement, True)
        with database(self.store) as db, transaction(db):
            db.execute("""CREATE TRIGGER fail_measurement_update BEFORE UPDATE ON evaluation_measurements
                          BEGIN SELECT RAISE(ABORT, 'injected measurement update failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.confirm(journal)
        self.assertNotIn("control_change", lookup_request(self.store, journal)["progress"])
        assignment = read_measurement(self.store, measurement["measurement_id"])["assignments"][0]
        self.assertFalse(assignment["active"])
        self.assertEqual(assignment["revision"], 0)
        self.assertEqual(assignment["pending_journal_id"], journal)
        with database(self.store) as db, transaction(db):
            db.execute("DROP TRIGGER fail_measurement_update")
        self.assertTrue(self.confirm(journal)["active"])


if __name__ == "__main__":
    unittest.main()
