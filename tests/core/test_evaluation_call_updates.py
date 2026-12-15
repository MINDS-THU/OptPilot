"""Call facts reconcile persisted protocol evidence without repeating effects."""

from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import test_evaluation_measurements as measurements_fixture
from optpilot._evaluation_call_updates import _method_observations, link_call_executions, reconcile_call_records, reconcile_call_request
from optpilot._evaluation_calls import admit_value_submission, bind_call_arguments, prepare_call_submission, read_call
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import prepare_execution
from optpilot._evaluation_measurements import bind_context_computation, read_measurement
from optpilot._evaluation_records import ingest_poll, read_connection, register_message_stream
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._experiment_store import database


class EvaluationCallUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.fixture = measurements_fixture.EvaluationMeasurementTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.measurement = self.fixture.running()
        bind_context_computation(self.store, self.measurement["measurement_id"], self.fixture.computation(self.measurement),
                                 coordinator_id="coordinator", at=11)
        self.actor = self.measurement["assignments"][0]["actor_run_id"]
        self.submission = {"type": "submit_value", "submission_id": "value-one", "measurement_id": self.measurement["measurement_id"],
                           "decision": "choose", "operation": "work", "value": 2}
        self.call = admit_value_submission(self.store, self.actor, self.submission, coordinator_id="coordinator", at=12)
        self.call = bind_call_arguments(self.store, self.call["call_id"], coordinator_id="coordinator", at=13)
        scope = self.computation("scope", self.fixture.task, "/spec/decisions/choose/arguments_scope",
                                 {"operation": "work", "arguments": 2, "request": None, "parameters": None})
        permissions = self.computation("permissions", self.fixture.evaluation, "/spec/permissions",
                                       {"principal": self.call["principal"], "service": "submit_value",
                                        "arguments": {key: value for key, value in self.submission.items() if key != "type"}})
        register_message_stream(self.store, connection_id="connection", sender_id="core", coordinator_id="coordinator", at=14)
        register_message_stream(self.store, connection_id="connection", sender_id="adapter", coordinator_id="coordinator", at=14)
        self.call = prepare_call_submission(self.store, self.call["call_id"], scope_computation_id=scope,
                                            permissions_computation_id=permissions, coordinator_id="coordinator", sender_id="core", at=15)
        self.call_id = self.call["call_id"]
        self.clock, self.sequence, self.requests = 20, 0, 0
        self.stream_sequences = {}

    def computation(self, step, owner, pointer, value):
        record = admit_computation(self.store, self.fixture.run, purpose="call_" + step, owner_version=owner,
                                    function_pointer=pointer, cause_key="call:" + self.call["call_id"] + ":" + step,
                                    input=value, resolution={})
        return finish_computation(self.store, record["computation_id"], output=True, at=14)["computation_id"]

    def snapshot(self, status="running", *, result_status="pending", result=None, uncertain=()):
        snapshot = {"call_id": self.call_id, "status": status, "uncertainty": bool(uncertain),
                    "uncertain_about": list(uncertain), "result_status": result_status}
        if result_status == "available":
            snapshot["result"] = result
        if status in ("failed", "rejected"):
            snapshot["error"] = {"code": "backend_error", "message": "observed failure", "details": None}
        return snapshot

    def method(self, snapshot=None, *, method="inspect_call", outcome="ok", request=None, accepted_at=None):
        self.requests += 1
        at = self.clock if accepted_at is None else accepted_at
        self.clock = max(self.clock, at) + 10
        if request is None:
            params = {"connection_id": "connection", "call_id": self.call_id}
            if method == "cancel_call":
                params["cancel_id"] = "cancel-" + str(self.requests)
            request = accept_request(self.store, channel="adapter", scope_id="", request_id="method-" + str(self.requests),
                                     method=method, params=params, evaluation_run_id=self.fixture.run,
                                     environment_version=self.fixture.fixture.environment, connection_id="connection", at=at)["journal_id"]
        reply = {"outcome": outcome}
        if snapshot is not None:
            reply["value"] = {"accepted": True, "snapshot": snapshot} if method == "cancel_call" else snapshot
        if outcome != "ok":
            reply["error"] = {"code": "vendor_unknown", "message": "pending or failed method", "details": None}
        reconcile_request(self.store, request, reply, at=at + 1)
        return request

    def apply(self, journal):
        self.clock += 1
        return reconcile_call_request(self.store, self.call_id, adapter_journal_id=journal, coordinator_id="coordinator", at=self.clock)

    def records(self, bodies, *, sender="adapter", connection="connection", environment=None, run=None, system="system"):
        messages = []
        for body in bodies:
            self.sequence += 1
            self.stream_sequences[sender] = self.stream_sequences.get(sender, 0) + 1
            messages.append({"message_id": "message-" + str(self.sequence), "sender_id": sender, "system_id": system,
                             "sequence": self.stream_sequences[sender], "system_time": None, "payload": body})
        after = read_connection(self.store, connection)["poll_cursor"]
        at = self.clock
        self.clock += 10
        journal = self.fixture.fixture.poll(messages, connection=connection, after=after, cursor="cursor-" + str(self.sequence),
                                             run=run or self.fixture.run, environment=environment, at=at)
        return ingest_poll(self.store, poll_journal_id=journal, coordinator_id="coordinator", received_at=at + 2)["record_ids"]

    def apply_records(self, ids):
        self.clock += 1
        return reconcile_call_records(self.store, self.call_id, ids, coordinator_id="coordinator", at=self.clock)

    def issues(self):
        with database(self.store) as db:
            return [{**dict(row), "evidence": read_json(db, row["evidence_blob"])} for row in db.execute(
                "SELECT * FROM evaluation_evidence_issues WHERE kind LIKE 'call_%' ORDER BY rowid")]

    def test_submit_terminal_method_reply_stays_frozen_while_call_advances(self):
        journal = self.call["adapter_journal_id"]
        self.method(self.snapshot("accepted"), method="submit_call", request=journal)
        frozen = lookup_request(self.store, journal)["terminal"]
        accepted = self.apply(journal)
        self.assertEqual(accepted["state"]["status"], "accepted")
        query = self.method(self.snapshot("succeeded", result_status="pending"))
        succeeded = self.apply(query)
        self.assertEqual(succeeded["state"]["status"], "succeeded")
        self.assertEqual(succeeded["state"]["result_status"], "pending")
        self.assertEqual(self.apply(journal), succeeded)
        self.assertEqual(lookup_request(self.store, journal)["terminal"], frozen)

    def test_cancel_ack_does_not_claim_physical_cancellation(self):
        requested = self.apply(self.method(self.snapshot("running"), method="cancel_call"))
        self.assertEqual(requested["state"]["status"], "running")
        confirmed = self.apply(self.method(self.snapshot("cancelled", result_status="unavailable", uncertain=("effects",))))
        self.assertEqual(confirmed["state"]["status"], "cancelled")
        self.assertTrue(confirmed["state"]["uncertainty"])
        self.assertEqual(confirmed["state"]["uncertain_about"], ["effects"])

    def test_nonterminal_method_result_can_advance_same_id_and_replay_is_noop(self):
        journal = self.method(self.snapshot("accepted", uncertain=("execution",)), outcome="unconfirmed")
        accepted = self.apply(journal)
        self.assertTrue(accepted["state"]["uncertainty"])
        reconcile_request(self.store, journal, {"outcome": "ok", "value": self.snapshot("running")}, at=self.clock)
        running = self.apply(journal)
        self.assertEqual(running["state"]["status"], "running")
        self.assertFalse(running["state"]["uncertainty"])
        self.assertEqual(self.apply(journal), running)
        receipt = lookup_request(self.store, journal)["progress"]["call_reconciliation"]
        self.assertEqual(len(receipt["observations"]), 2)

    def test_method_failure_without_snapshot_does_not_change_physical_state(self):
        before = read_call(self.store, self.call_id)["state"]
        failed = self.apply(self.method(outcome="failed"))
        self.assertEqual(failed["state"], before)
        self.assertEqual(self.apply(self.method(outcome="unconfirmed"))["state"], before)

    def test_older_method_does_not_clear_newer_uncertainty_or_regress_result(self):
        old = self.method(self.snapshot("running", result_status="unavailable"), accepted_at=20)
        new = self.method(self.snapshot("running", uncertain=("effects",)), accepted_at=30)
        current = self.apply(new)
        delayed = self.apply(old)
        self.assertEqual(delayed["state"], current["state"])

    def test_equal_request_times_preserve_uncertainty_across_distinct_journals(self):
        clear = self.method(self.snapshot("running"), accepted_at=20)
        uncertain = self.method(self.snapshot("running", uncertain=("effects",)), accepted_at=20)
        current = self.apply(uncertain)
        self.assertEqual(self.apply(clear)["state"], current["state"])
        # Reconciliation order cannot hide the tied evidence from later raw
        # records either; only a strictly later query can confirm these effects.
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["effects"])
        self.assertFalse(self.apply(self.method(self.snapshot("running")))["state"]["uncertainty"])

    def test_equal_request_times_can_add_uncertainty_and_same_journal_can_resolve_it(self):
        clear = self.method(self.snapshot("running"), accepted_at=20)
        uncertain = self.method(self.snapshot("running", uncertain=("effects",)), outcome="unconfirmed", accepted_at=20)
        self.apply(clear)
        self.assertEqual(self.apply(uncertain)["state"]["uncertain_about"], ["effects"])
        reconcile_request(self.store, uncertain, {"outcome": "ok", "value": self.snapshot("running")}, at=self.clock)
        self.assertFalse(self.apply(uncertain)["state"]["uncertainty"])

    def test_tied_adapter_method_receipts_keep_original_journal_order(self):
        submit = self.call["adapter_journal_id"]
        accepted_at = lookup_request(self.store, submit)["accepted_at"]
        self.method(self.snapshot("running", uncertain=("execution",)), method="submit_call", request=submit)
        inspect = self.method(self.snapshot("running", uncertain=("effects",)), accepted_at=accepted_at)
        cancel = self.method(self.snapshot("running", uncertain=("acceptance",)), method="cancel_call", accepted_at=accepted_at)
        for journal in (cancel, submit, inspect):
            self.apply(journal)
        with database(self.store) as db:
            observations = _method_observations(db, self.call)
        self.assertEqual([(journal, at, reasons) for journal, at, _, reasons in observations], [
            (submit, accepted_at, ["execution"]),
            (inspect, accepted_at, ["effects"]),
            (cancel, accepted_at, ["acceptance"]),
        ])
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["effects", "execution", "acceptance"])
        self.assertFalse(self.apply(self.method(self.snapshot("running")))["state"]["uncertainty"])

    def test_same_call_snapshot_on_another_connection_cannot_become_a_receipt(self):
        fixture = self.fixture.fixture
        evaluation = fixture.save_evaluation("other-evaluation", fixture.environment)
        run = fixture.launch("other-run", evaluation)
        fixture.open("other-connection", run=run)
        journal = fixture.request("inspect_call", {"connection_id": "other-connection", "call_id": self.call_id},
                                  self.snapshot("running", uncertain=("effects",)), connection="other-connection", run=run)
        before = read_call(self.store, self.call_id)
        with self.assertRaisesRegex(ValueError, "different Evaluation, Environment or connection"):
            self.apply(journal)
        self.assertNotIn("call_reconciliation", lookup_request(self.store, journal)["progress"])
        self.assertEqual(read_call(self.store, self.call_id), before)

    def test_overlapping_queries_cannot_clear_uncertainty_by_acceptance_order(self):
        uncertain = self.method(self.snapshot("running", uncertain=("effects",)), accepted_at=20)
        overlapping = self.method(self.snapshot("running"), accepted_at=21)
        current = self.apply(uncertain)
        self.assertEqual(self.apply(overlapping)["state"], current["state"])
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["effects"])
        # This request was accepted after those observations were committed.
        confirmed = self.apply(self.method(self.snapshot("running")))
        self.assertFalse(confirmed["state"]["uncertainty"])
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        self.assertFalse(self.apply_records(raw)["state"]["uncertainty"])

    def test_reverse_overlapping_queries_add_new_uncertainty_without_losing_results(self):
        uncertain = self.method(self.snapshot("succeeded", uncertain=("effects",)), accepted_at=20)
        clear = self.method(self.snapshot("succeeded", result_status="available", result=7), accepted_at=21)
        self.apply(clear)
        delayed = self.apply(uncertain)
        self.assertEqual(delayed["state"]["status"], "succeeded")
        self.assertEqual(delayed["state"]["result"], 7)
        self.assertEqual(delayed["state"]["uncertain_about"], ["effects"])
        self.assertEqual(self.apply(uncertain), delayed)
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("succeeded")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["effects"])
        self.assertFalse(self.apply(self.method(self.snapshot("succeeded")))["state"]["uncertainty"])

    def test_same_journal_evolution_behind_newer_query_replaces_only_its_own_uncertainty(self):
        older = self.method(self.snapshot("running", uncertain=("effects",)), outcome="unconfirmed", accepted_at=20)
        newer = self.method(self.snapshot("running", uncertain=("execution",)), accepted_at=21)
        self.apply(newer)
        delayed = self.apply(older)
        self.assertEqual(set(delayed["state"]["uncertain_about"]), {"effects", "execution"})
        reconcile_request(self.store, older, {"outcome": "ok", "value": self.snapshot("running")}, at=self.clock)
        evolved = self.apply(older)
        self.assertEqual(evolved["state"]["uncertain_about"], ["execution"])
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["execution"])

    def test_lower_status_method_can_add_effects_uncertainty_without_reverting_success(self):
        older = self.method(self.snapshot("accepted", uncertain=("effects",)), accepted_at=20)
        self.apply(self.method(self.snapshot("succeeded", result_status="available", result=7), accepted_at=21))
        delayed = self.apply(older)
        self.assertEqual(delayed["state"]["status"], "succeeded")
        self.assertEqual(delayed["state"]["result"], 7)
        self.assertEqual(delayed["state"]["uncertain_about"], ["effects"])
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("succeeded")}])
        self.assertEqual(self.apply_records(raw)["state"]["uncertain_about"], ["effects"])

    def test_delayed_status_can_supply_result_without_regressing_terminal_facts(self):
        delayed = self.method(self.snapshot("accepted", result_status="available", result=7), accepted_at=20)
        current = self.apply(self.method(self.snapshot("succeeded", uncertain=("effects",)), accepted_at=30))
        acquired = self.apply(delayed)
        self.assertEqual(acquired["state"]["status"], "succeeded")
        self.assertEqual(acquired["state"]["uncertain_about"], current["state"]["uncertain_about"])
        self.assertEqual(acquired["state"]["result_status"], "available")
        self.assertEqual(acquired["state"]["result"], 7)
        self.assertEqual(self.apply(delayed), acquired)

    def test_delayed_raw_status_validates_new_result_and_preserves_nonsuccess_conflicts(self):
        ids = self.records([{"type": "call_status", "snapshot": self.snapshot("accepted", result_status="available", result="bad")},
                            {"type": "call_status", "snapshot": self.snapshot("succeeded")}])
        self.apply_records([ids[1]])
        invalid = self.apply_records([ids[0]])
        self.assertEqual(invalid["state"]["status"], "succeeded")
        self.assertEqual(invalid["state"]["result_status"], "incomplete")
        self.assertEqual(invalid["state"]["error"]["code"], "protocol_error")
        repaired = self.apply_records(self.records([{"type": "call_status", "snapshot": self.snapshot("accepted", result_status="available", result=7)}]))
        self.assertEqual(repaired["state"]["result"], 7)
        self.assertEqual(repaired["state"]["status"], "succeeded")

    def test_delayed_successful_value_conflicts_with_prior_nonsuccess_terminal(self):
        failed = self.apply(self.method(self.snapshot("failed", result_status="unavailable")))
        delayed = self.apply(self.method(self.snapshot("accepted", result_status="available", result=7)))
        self.assertEqual(delayed["state"], failed["state"])
        self.assertEqual(self.issues()[-1]["kind"], "call_identity_conflict")

    def test_method_accepted_before_raw_evidence_cannot_clear_its_effects_uncertainty(self):
        old_query = self.method(self.snapshot("running"), accepted_at=20)
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running", uncertain=("effects",))}])
        uncertain = self.apply_records(raw)
        self.assertEqual(self.apply(old_query)["state"], uncertain["state"])
        # A new query admitted after the raw fact was committed can confirm it.
        confirmed = self.apply(self.method(self.snapshot("running")))
        self.assertFalse(confirmed["state"]["uncertainty"])

    def test_later_ingestion_does_not_prove_raw_snapshot_newer_than_method_uncertainty(self):
        self.apply(self.method(self.snapshot("running", uncertain=("effects",))))
        raw = self.records([{"type": "call_status", "snapshot": self.snapshot("running")}])
        preserved = self.apply_records(raw)
        self.assertEqual(preserved["state"]["uncertain_about"], ["effects"])
        self.assertFalse(self.apply(self.method(self.snapshot("running")))["state"]["uncertainty"])

    def test_nonterminal_acquired_value_and_conflicting_nonsuccess_are_both_retained_as_evidence(self):
        original = self.apply(self.method(self.snapshot("accepted", result_status="available", result=2)))
        conflicted = self.apply(self.method(self.snapshot("failed", result_status="unavailable")))
        self.assertEqual(conflicted["state"], original["state"])
        self.assertEqual(conflicted["state"]["result"], 2)
        self.assertEqual(self.issues()[-1]["kind"], "call_identity_conflict")

    def test_status_progress_event_and_result_records_dedup_in_position_order(self):
        ids = self.records([
            {"type": "call_status", "snapshot": self.snapshot("accepted")},
            {"type": "call_progress", "call_id": self.call_id, "data": 50},
            {"type": "event", "event": "sensor", "call_id": self.call_id, "data": 7},
            {"type": "call_status", "snapshot": self.snapshot("running", uncertain=("effects",))},
        ])
        self.apply_records([ids[3]])
        linked = self.apply_records([ids[2], ids[0], ids[1], ids[0]])
        self.assertEqual(linked["state"]["status"], "running")
        self.assertEqual(linked["state"]["uncertain_about"], ["effects"])
        self.assertEqual(linked["record_ids"][-4:], ids)
        self.assertEqual(self.apply_records(ids), linked)
        completed = self.apply_records(self.records([{"type": "call_result", "call_id": self.call_id, "result": 9}]))
        self.assertEqual(completed["state"]["status"], "succeeded")
        self.assertEqual(completed["state"]["result"], 9)
        self.assertEqual(completed["state"]["uncertain_about"], ["effects"])

    def test_terminal_conflict_and_changed_acquired_value_keep_original_facts(self):
        first = self.apply(self.method(self.snapshot("succeeded", result_status="available", result=4)))
        failed = self.apply(self.method(self.snapshot("failed", result_status="unavailable")))
        self.assertEqual(failed["state"], first["state"])
        changed = self.apply(self.method(self.snapshot("succeeded", result_status="available", result=5)))
        self.assertEqual(changed["state"]["result"], 4)
        self.assertEqual(len(self.issues()), 2)

    def test_invalid_business_result_retains_raw_record_and_marks_incomplete(self):
        raw = {"type": "call_result", "call_id": self.call_id, "result": {"bad": "integer required"}}
        ids = self.records([raw])
        result = self.apply_records(ids)
        self.assertEqual(result["state"]["status"], "succeeded")
        self.assertEqual(result["state"]["result_status"], "incomplete")
        self.assertEqual(result["state"]["error"]["code"], "protocol_error")
        self.assertNotIn("result", result["state"])
        with database(self.store) as db:
            ref = db.execute("SELECT envelope_blob FROM evaluation_message_records WHERE record_id=?", (ids[0],)).fetchone()[0]
            self.assertEqual(read_json(db, ref)["payload"], raw)
        issues = self.issues()
        self.assertEqual(self.apply_records(ids), result)
        self.assertEqual(self.issues(), issues)

    def test_invalid_method_business_result_preserves_method_reply(self):
        snapshot = self.snapshot("succeeded", result_status="available", result="bad")
        journal = self.method(snapshot)
        result = self.apply(journal)
        self.assertEqual(result["state"]["result_status"], "incomplete")
        self.assertEqual(lookup_request(self.store, journal)["terminal"]["value"], snapshot)
        recovered = self.apply(self.method(self.snapshot("succeeded", result_status="available", result=2)))
        self.assertEqual(recovered["state"]["result"], 2)

    def test_valid_acquired_result_survives_later_unavailable_and_invalid_results(self):
        self.apply(self.method(self.snapshot("succeeded", result_status="available", result=2)))
        later = self.apply(self.method(self.snapshot("succeeded", result_status="unavailable")))
        self.assertEqual(later["state"]["result"], 2)
        invalid = self.apply_records(self.records([{"type": "call_result", "call_id": self.call_id, "result": None}]))
        self.assertEqual(invalid["state"]["result_status"], "available")
        self.assertEqual(invalid["state"]["result"], 2)
        self.assertTrue(self.issues())

    def test_late_result_after_measurement_end_does_not_reopen_measurement(self):
        # The fixture's control helpers use their established confirmation times;
        # call facts are independent and may already be later observations.
        self.fixture.close(self.measurement)
        self.fixture.confirm(self.fixture.control(self.measurement, False))
        ended = self.fixture.finish(self.measurement, boundary=measurements_fixture.boundary(1, 16, None), at=16)
        result = self.apply_records(self.records([{"type": "call_result", "call_id": self.call_id, "result": 3}]))
        self.assertEqual(result["state"]["status"], "succeeded")
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"]), ended)

    def test_wrong_snapshot_identity_is_evidence_not_a_new_call(self):
        snapshot = {**self.snapshot(), "call_id": "other-call"}
        original = read_call(self.store, self.call_id)["state"]
        result = self.apply(self.method(snapshot))
        self.assertEqual(result["state"], original)
        self.assertEqual(self.issues()[-1]["kind"], "call_identity_conflict")

    def test_malformed_method_snapshot_is_preserved_and_receipted_once(self):
        journal = self.method({"status": "invented"})
        result = self.apply(journal)
        self.assertEqual(result["state"]["status"], "submitted")
        self.assertEqual(len(self.issues()), 1)
        self.assertEqual(self.apply(journal), result)
        self.assertEqual(len(self.issues()), 1)

    def test_foreign_record_and_wrong_coordinator_are_rejected(self):
        ids = self.records([{"type": "event", "event": "sensor", "call_id": "other-call", "data": 2}])
        with self.assertRaisesRegex(ValueError, "this call"):
            self.apply_records(ids)
        with self.assertRaises(ValueError):
            reconcile_call_records(self.store, self.call_id, [], coordinator_id="other", at=self.clock)

    def test_same_system_wrong_environment_is_rejected_but_shared_same_environment_is_allowed(self):
        fixture = self.fixture.fixture
        environment = fixture.save_environment("other-environment")
        evaluation = fixture.save_evaluation("other-evaluation", environment)
        run = fixture.launch("other-run", evaluation)
        fixture.open("other-connection", environment=environment, run=run)
        fixture.stream("other-sender", "other-connection")
        body = {"type": "event", "event": "sensor", "call_id": self.call_id, "data": 2}
        foreign = self.records([body], sender="other-sender", connection="other-connection", environment=environment, run=run)
        with self.assertRaisesRegex(ValueError, "Environment and system"):
            self.apply_records(foreign)
        shared_evaluation = fixture.save_evaluation("shared-evaluation", fixture.environment)
        shared_run = fixture.launch("shared-run", shared_evaluation)
        fixture.open("shared-connection", environment=fixture.environment, run=shared_run)
        fixture.stream("shared-sender", "shared-connection")
        shared = self.records([body], sender="shared-sender", connection="shared-connection",
                               environment=fixture.environment, run=shared_run)
        self.assertIn(shared[0], self.apply_records(shared)["record_ids"])

    def test_evidence_cannot_promote_never_dispatched_local_rejection(self):
        rejected = admit_value_submission(self.store, self.actor, {**self.submission, "submission_id": "second-cause"},
                                           coordinator_id="coordinator", at=16)
        self.assertEqual(rejected["state"]["status"], "rejected")
        self.assertIsNone(rejected["adapter_journal_id"])
        records = self.records([{"type": "call_result", "call_id": rejected["call_id"], "result": 2}])
        with self.assertRaisesRegex(ValueError, "prepared Adapter intent"):
            reconcile_call_records(self.store, rejected["call_id"], records, coordinator_id="coordinator", at=self.clock)
        self.assertEqual(read_call(self.store, rejected["call_id"]), rejected)

    def test_reconciliation_time_cannot_precede_evidence_and_exact_retry_ignores_time(self):
        journal = self.method(self.snapshot("running"))
        original = read_call(self.store, self.call_id)
        with self.assertRaisesRegex(ValueError, "source evidence"):
            reconcile_call_request(self.store, self.call_id, adapter_journal_id=journal, coordinator_id="coordinator", at=19)
        self.assertEqual(read_call(self.store, self.call_id), original)
        applied = self.apply(journal)
        self.assertEqual(reconcile_call_request(self.store, self.call_id, adapter_journal_id=journal,
                                               coordinator_id="coordinator", at=1), applied)

    def test_reconciliation_receipt_is_protected_and_parallel_replay_is_idempotent(self):
        journal = self.method(self.snapshot("succeeded", result_status="available", result=4))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: reconcile_call_request(self.store, self.call_id, adapter_journal_id=journal,
                                                                   coordinator_id="coordinator", at=40), range(4)))
        self.assertTrue(all(result == results[0] for result in results))
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal, {"call_reconciliation": {"call_id": "forged"}})

    def test_failure_rolls_back_snapshot_record_links_and_issue(self):
        ids = self.records([{"type": "call_result", "call_id": self.call_id, "result": "invalid"}])
        original = read_call(self.store, self.call_id)
        before = self.issues()
        with patch("optpilot._evaluation_call_updates._update", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.apply_records(ids)
        self.assertEqual(read_call(self.store, self.call_id), original)
        self.assertEqual(self.issues(), before)

    def execution(self, identity, *, links):
        description = {"backend_id": "backend", "config_schema": True, "input_schema": True, "request_schema": True,
                       "result_schema": True, "tools": {}, "meters": {}}
        binding = {"adapter": self.fixture.fixture.program, "config": None, "credentials": {}}
        return prepare_execution(self.store, submission_id=identity, backend_binding=binding, backend_description=description,
                                 input=None, prepared={"ready": True, "request": None, "issues": [], "estimates": {}, "versions": []},
                                 links=links, at=self.clock)

    def test_backend_execution_links_require_actual_call_association_and_do_not_imply_success(self):
        actual = self.execution("actual", links=[{"kind": "call", "id": self.call_id}])
        linked = link_call_executions(self.store, self.call_id, [actual["execution_id"], actual["execution_id"]],
                                      coordinator_id="coordinator", at=self.clock + 1)
        self.assertEqual(linked["execution_ids"], [actual["execution_id"]])
        self.assertEqual(linked["state"]["status"], "submitted")
        self.assertEqual(link_call_executions(self.store, self.call_id, [actual["execution_id"]], coordinator_id="coordinator", at=1), linked)
        unrelated = self.execution("unrelated", links=[{"kind": "evaluation_run", "id": self.fixture.run}])
        with self.assertRaisesRegex(ValueError, "explicitly identify"):
            link_call_executions(self.store, self.call_id, [unrelated["execution_id"]], coordinator_id="coordinator", at=self.clock + 2)


if __name__ == "__main__":
    unittest.main()
