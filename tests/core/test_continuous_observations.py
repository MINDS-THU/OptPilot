"""Continuous observation source boundaries, identity and delivery grants."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_evaluation_projections as baseline
from optpilot._candidate_delivery import authorized_program_input
from optpilot._continuous_observations import read_continuous_observation_input, read_next_continuous_observation_input
from optpilot._evaluation_measurements import request_measurement_close, read_measurement, stage_control_change, confirm_control_change
from optpilot._evaluation_projections import admit_projection, finish_projection
from optpilot._evaluation_computations import finish_computation, computation_measurement_ids
from optpilot._evaluation_requests import lookup_request, accept_request, reconcile_request
from optpilot._evaluation_system_requests import current_reply_handle
from optpilot._evaluation_program_messages import append_program_message
from test_evaluation_records import message


class ContinuousObservationTests(unittest.TestCase):
    def setUp(self):
        self.f = baseline.EvaluationProjectionsTest(methodName="test_continuous_request_initial_keeps_original_cut")
        cls = baseline.fixtures.fixtures.EvaluationMeasurementTests
        original = cls.save
        def save(instance, document, name):
            document = deepcopy(document)
            if name == "interactive-task":
                observe = document["spec"]["decisions"]["choose"]["observe"]
                observe["sources"]["request"]["missing"] = "pass"
                observe["sources"]["calls"] = {"kind": "calls", "name": "work", "window": "measurement", "take": "history", "origin": "measurement" if self._testMethodName == "test_external_call_does_not_match_measurement_origin" else "system"}
            return original(instance, document, name)
        with patch.object(cls, "save", save):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor, self.measurement = self.f.store, self.f.actor, self.f.measurement
        self.scope = {"measurement_id": self.measurement["measurement_id"], "decision": "choose", "sender_ids": ["interactive-sender"]}

    def poll(self, at, gap=False):
        fixture = self.f.f.f.fixture
        journal = fixture.poll([], connection="interactive-connection", after=self.f.f.cursor, run=self.f.f.f.run, at=at-.5, gap=gap)
        receipt = fixture.ingest(journal, at=at)
        self.f.f.cursor = receipt["cursor"]
        return journal

    def next(self, handle=None, poll=None):
        return read_next_continuous_observation_input(self.store, self.actor, **self.scope, reply_handle=handle, poll_journal_id=poll)

    def admit(self, plan, at):
        return admit_projection(self.store, plan, resolution=None if plan["source"]["missing_error"] else {}, at=at)

    def settle(self, plan, at, value=1):
        row = self.admit(plan, at)
        if row["finished_at"] is None:
            finish_computation(self.store, row["computation_id"], output=value, at=at+.1)
        return finish_projection(self.store, row["computation_id"], at=at+.2)

    def join(self, at=12):
        return self.settle(self.next(poll=self.poll(at)), at+.1)

    def test_join_and_record_updates_are_proven_and_serial(self):
        joined = self.join()
        self.assertNotIn("reply_handle", joined["delivery"]["envelope"]["payload"])
        self.assertEqual(joined["cause"]["trigger"]["kind"], "join")
        first = self.f.f.record({"type": "event", "event": "sensor", "data": 3}, at=13)
        second = self.f.f.record({"type": "event", "event": "sensor", "data": 3}, at=14)
        plan = self.next()
        self.assertEqual(plan["cause"]["trigger"]["record_id"], first)
        self.assertEqual(plan["source"]["input"]["context"]["read_at"]["position"], 1)
        admitted = self.admit(plan, 15)
        self.assertEqual(self.next(), plan)
        with self.assertRaisesRegex(ValueError, "pending"):
            read_continuous_observation_input(self.store, self.actor, **self.scope, trigger={"kind": "record", "record_id": second})
        finish_computation(self.store, admitted["computation_id"], output=3, at=16)
        finish_projection(self.store, admitted["computation_id"], at=17)
        next_plan = self.next()
        self.assertEqual(next_plan["cause"]["trigger"]["record_id"], second)
        self.assertNotEqual(plan["cause"]["identity"], next_plan["cause"]["identity"])
        self.settle(next_plan, 18)
        self.assertIsNone(self.next())

    def test_live_request_uses_exact_matching_records_after_its_immutable_initial(self):
        self.f.f.record({"type": "event", "event": "sensor", "data": 1}, at=12)
        handle, original = self.f.request(at=13)
        initial = self.next(handle)
        record_one = self.f.f.record({"type": "event", "event": "sensor", "data": 99}, at=14)
        record_two = self.f.f.record({"type": "event", "event": "sensor", "data": 99}, at=15)
        self.assertEqual(initial["cause"]["read_at"], baseline.boundary(2, 13))
        self.settle(initial, 16)
        poll = self.poll(17)
        with self.assertRaisesRegex(ValueError, "original source records"):
            read_continuous_observation_input(self.store, self.actor, **self.scope, reply_handle=handle,
                trigger={"kind": "catchup", "poll_journal_id": poll})
        for identity, at in ((record_one, 18), (record_two, 19)):
            update = self.next(handle, poll)
            self.assertEqual(update["cause"]["trigger"]["kind"], "record")
            self.assertEqual(update["cause"]["trigger"]["record_id"], identity)
            self.assertEqual(update["cause"]["trigger"]["original_record_id"], original)
            self.assertEqual(update["source"]["input"]["sources"]["request"]["value"], 17)
            self.assertEqual(update["source"]["input"]["sources"]["latest"]["value"]["payload"]["data"], 99)
            self.settle(update, at)
        self.assertEqual(self.f.plan(handle), initial)
        self.assertIsNone(self.next(handle, self.poll(20)))

    def test_closed_trigger_and_forged_cut_are_rejected(self):
        poll = self.poll(12)
        for trigger in ({"kind": "join", "poll_journal_id": poll, "read_at": baseline.boundary(0, 12)},
                        {"kind": "timer", "seconds": 1}, {"kind": "join", "poll_journal_id": "missing"}):
            with self.subTest(trigger=trigger), self.assertRaises(ValueError):
                read_continuous_observation_input(self.store, self.actor, **self.scope, trigger=trigger)
        plan = self.next(poll=poll)
        altered = deepcopy(plan)
        altered["cause"]["read_at"]["wall_time"] = 999
        with self.assertRaises(ValueError):
            self.admit(altered, 13)
        self.poll(14)
        with self.assertRaisesRegex(ValueError, "current"):
            self.admit(plan, 15)

    def test_gap_proof_triggers_only_one_availability_change_not_empty_polls(self):
        self.f.f.record({"type": "event", "event": "sensor", "data": 1}, at=12)
        self.join(13)
        self.poll(14)
        self.assertIsNone(self.next())
        journal = self.poll(15, gap=True)
        issue = lookup_request(self.store, journal)["progress"]["record_ingestion"]["issue_ids"][0]
        plan = self.next()
        self.assertEqual(plan["cause"]["trigger"], {"kind": "gap", "issue_id": issue})
        self.assertFalse(plan["source"]["input"]["sources"]["latest"]["available"])
        self.settle(plan, 16)
        self.poll(17, gap=True)
        self.assertIsNone(self.next())

    def test_current_gate_suppresses_retained_program_observations_after_closing(self):
        joined = self.join()
        envelope = joined["delivery"]["envelope"]
        self.assertEqual(authorized_program_input(self.store, self.actor, envelope["message_id"]), envelope)
        self.f.f.record({"type": "event", "event": "sensor", "data": 2}, at=13)
        row = self.admit(self.next(), 14)
        request_measurement_close(self.store, self.measurement["measurement_id"], reason="procedure", coordinator_id="coordinator", at=15)
        finish_computation(self.store, row["computation_id"], output=2, at=16)
        finished = finish_projection(self.store, row["computation_id"], at=17)
        self.assertIsNone(finished["delivery"])
        self.assertEqual(finished["output"], 2)
        self.assertIsNone(authorized_program_input(self.store, self.actor, envelope["message_id"]))
        self.assertEqual(computation_measurement_ids(self.store, row["computation_id"]), [self.measurement["measurement_id"]])

    def test_call_trigger_uses_exact_authorized_source_not_generic_poll_activity(self):
        self.join()
        request_record = self.f.f.record({"type": "operation_requested", "operation": "work", "request_id": "unused", "data": 7}, at=13)
        self.assertIsNone(self.next())
        with self.assertRaisesRegex(ValueError, "exact declared Sources"):
            read_continuous_observation_input(self.store, self.actor, **self.scope, trigger={"kind": "record", "record_id": request_record})
        call_record = self.f.f.record({"type": "call", "call_id": "external-call", "operation": "work", "arguments": 7}, at=14)
        plan = self.next()
        self.assertEqual(plan["cause"]["trigger"]["record_id"], call_record)
        self.assertEqual(plan["source"]["input"]["sources"]["calls"]["value"][0]["payload"]["call_id"], "external-call")

    def test_two_request_scopes_progress_independently(self):
        first, _ = self.f.request("r1", 17, 13)
        second, _ = self.f.request("r2", 18, 14)
        one, two = self.next(first), self.next(second)
        pending = self.admit(one, 15)
        self.settle(two, 16, 18)
        self.assertEqual(self.next(first), one)
        finish_computation(self.store, pending["computation_id"], output=17, at=17)
        finish_projection(self.store, pending["computation_id"], at=18)
        empty_poll = self.poll(19)
        for handle in (first, second):
            self.assertIsNone(self.next(handle, empty_poll))
        update = self.f.f.record({"type": "event", "event": "sensor", "data": 8}, at=23)
        plans = [self.next(handle) for handle in (first, second)]
        self.assertEqual([plan["cause"]["trigger"]["record_id"] for plan in plans], [update, update])
        self.assertEqual([plan["source"]["input"]["sources"]["request"]["value"] for plan in plans], [17, 18])
        self.assertNotEqual(plans[0]["cause"]["identity"], plans[1]["cause"]["identity"])

    def test_later_recipient_keeps_original_request_then_immediately_catches_up(self):
        # This existing fixture creates an older original request followed by a
        # new measurement/start/context and a later reply allocation.
        self.f.test_new_recipient_reads_original_request_before_its_measurement()
        handle = current_reply_handle(self.store, "system", "old")
        self.scope["measurement_id"] = handle["measurement_id"]
        plan = self.next(handle["handle"], self.poll(34))
        self.assertEqual(plan["cause"]["trigger"]["kind"], "catchup")
        self.assertEqual(plan["source"]["input"]["sources"]["request"]["value"], 17)
        self.assertEqual(plan["source"]["input"]["sources"]["latest"]["value"]["payload"]["data"], 99)
        self.assertEqual(plan["source"]["input"]["context"]["read_at"]["wall_time"], 34)
        self.settle(plan, 35)

    def test_assignment_revision_fences_delivery_but_keeps_historical_computation_valid(self):
        joined = self.join()
        self.f.f.record({"type": "event", "event": "sensor", "data": 5}, at=13)
        row = self.admit(self.next(), 14)
        assignment = read_measurement(self.store, self.measurement["measurement_id"])["assignments"][0]
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="revoke-current", method="set_access",
            params={"connection_id": "interactive-connection", "assignment_id": assignment["assignment_id"],
                "expected_revision": assignment["revision"], "active": False, "control": None},
            evaluation_run_id=self.f.f.f.run, environment_version=self.f.f.f.fixture.environment,
            connection_id="interactive-connection", at=15)
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=journal["journal_id"], coordinator_id="coordinator")
        reconcile_request(self.store, journal["journal_id"], {"outcome": "ok", "value": {
            "assignment_id": assignment["assignment_id"], "revision": assignment["revision"]+1,
            "active": False, "boundary": baseline.boundary(1, 16)}}, at=16)
        confirm_control_change(self.store, adapter_journal_id=journal["journal_id"], coordinator_id="coordinator", at=17)
        self.assertEqual(computation_measurement_ids(self.store, row["computation_id"]), [self.measurement["measurement_id"]])
        finish_computation(self.store, row["computation_id"], output=5, at=18)
        finished = finish_projection(self.store, row["computation_id"], at=19)
        self.assertIsNone(finished["delivery"])
        self.assertIsNone(authorized_program_input(self.store, self.actor, joined["delivery"]["message_id"]))

    def test_unproven_continuous_request_initial_is_not_deliverable(self):
        handle, _ = self.f.request(at=13)
        stored = append_program_message(self.store, self.actor, "unproven-continuous-initial", {
            "type": "observation", "measurement_id": self.measurement["measurement_id"], "decision": "choose",
            "observation_id": "not-a-projection", "phase": "initial", "available": True, "data": 3,
            "reply_handle": handle, "operation": "work"}, at=14)
        self.assertIsNone(authorized_program_input(self.store, self.actor, stored["message_id"]))

    def test_matching_message_id_cannot_deliver_before_projection_finishes(self):
        plan = self.next(poll=self.poll(12))
        row = self.admit(plan, 13)
        cause = row["cause"]
        payload = {**cause["notice"], "available": True, "data": 3}
        append_program_message(self.store, self.actor, cause["delivery_id"], payload, at=14)
        self.assertIsNone(authorized_program_input(self.store, self.actor, cause["delivery_id"]))
        finish_computation(self.store, row["computation_id"], output=3, at=15)
        self.assertIsNone(authorized_program_input(self.store, self.actor, cause["delivery_id"]))

    def test_matching_message_id_cannot_deliver_a_different_projection_value(self):
        row = self.admit(self.next(poll=self.poll(12)), 13)
        cause = row["cause"]
        finish_computation(self.store, row["computation_id"], output=3, at=14)
        payload = {**cause["notice"], "available": True, "data": 5}
        append_program_message(self.store, self.actor, cause["delivery_id"], payload, at=15)
        self.assertIsNone(authorized_program_input(self.store, self.actor, cause["delivery_id"]))
        with self.assertRaisesRegex(ValueError, "does not match its finished projection"):
            finish_projection(self.store, row["computation_id"], at=16)

    def test_external_call_does_not_match_measurement_origin(self):
        self.join()
        external = self.f.f.record({"type": "call", "call_id": "external", "operation": "work", "arguments": 7}, at=13)
        self.assertIsNone(self.next())
        with self.assertRaisesRegex(ValueError, "exact declared Sources"):
            read_continuous_observation_input(self.store, self.actor, **self.scope, trigger={"kind": "record", "record_id": external})

    def test_ungranted_sender_event_does_not_create_observation_or_timing_notice(self):
        self.join()
        fixture = self.f.f.f.fixture
        fixture.stream("private-sender", "interactive-connection")
        journal = fixture.poll([message(sender="private-sender")], connection="interactive-connection", after=self.f.f.cursor,
                               run=self.f.f.f.run, at=12.5)
        receipt = fixture.ingest(journal, at=13)
        self.f.f.cursor = receipt["cursor"]
        self.assertIsNone(self.next())
        with self.assertRaisesRegex(ValueError, "exact declared Sources"):
            read_continuous_observation_input(self.store, self.actor, **self.scope,
                trigger={"kind": "record", "record_id": receipt["record_ids"][0]})

if __name__ == '__main__':
    unittest.main()
