"""Real close/projection records with explicit orchestration-only doubles."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import test_evaluation_projections as fixtures
from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._evaluation_call_updates import reconcile_call_records, reconcile_call_request
from optpilot._evaluation_computations import finish_computation
from optpilot._evaluation_measurements import (
    confirm_control_change, finish_measurement, read_measurement,
    request_measurement_close, stage_control_change,
)
from optpilot._evaluation_program_messages import read_program_messages
from optpilot._evaluation_projections import admit_projection, finish_projection
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._interaction_coordinator import InteractionCoordinator


class InteractionDeliveryOrderTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationProjectionsTest("test_local_rejection_omits_unbound_arguments_and_keeps_private_error_out_of_notice")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.measurement = self.f.store, self.f.measurement
        self.call = self.f.make_call()
        self.record = None
        if self._testMethodName != "test_genuinely_later_result_can_follow_existing_end_notice":
            self.record = self.f.f.record({"type": "call_result", "call_id": self.call["call_id"], "result": 9}, at=18)
            reconcile_call_records(self.store, self.call["call_id"], [self.record], coordinator_id="coordinator", at=19)
        self.deliveries = []
        self.feedback_delivery_phase = "sent"
        self.ready = True
        self.coordinator = self.make_coordinator()

    def make_coordinator(self):
        environment = self.call["environment_version"]
        host = SimpleNamespace(provider_id="scripted", deployment={})
        transport = SimpleNamespace(environment_version=environment, binding={"provider_id": "scripted", "deployment": {}})
        candidates = SimpleNamespace(
            ensure=lambda actor: None, observe=lambda actor, **kw: None, receive=lambda actor, **kw: [],
            deliver=self.deliver,
            measurement_use=lambda *args, **kw: None,
        )
        coordinator = InteractionCoordinator(self.store, self.f.f.f.run, environment_version=environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=candidates)
        # All original system facts are already in the real ledger. No provider
        # polling or function subprocess is claimed by these ordering tests.
        coordinator.refresh_calls = lambda connection: None
        coordinator.route_requests = lambda connection: None
        if self._testMethodName == "test_genuinely_later_result_can_follow_existing_end_notice":
            coordinator.receive = lambda actor: None
        coordinator.project = Mock(wraps=self.project)
        return coordinator

    def deliver(self, actor, envelope):
        self.deliveries.append(envelope)
        phase = self.feedback_delivery_phase if envelope["payload"]["type"] == "call_feedback" else "sent"
        return {"message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": phase}

    def project(self, plan):
        row = admit_projection(self.store, plan, resolution={} if plan["source"]["function_pointer"] else None)
        if row["computation_id"] is None:
            return True
        if not self.ready:
            return False
        if row["finished_at"] is None:
            finish_computation(self.store, row["computation_id"], output=9)
        finish_projection(self.store, row["computation_id"])
        return True

    def close_measurement(self):
        position = 1 if self.record is None else 2
        closed = request_measurement_close(self.store, self.measurement["measurement_id"], "procedure", coordinator_id="coordinator", at=20)
        assignment = closed["assignments"][0]
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="revoke", method="set_access",
            params={"connection_id": self.call["connection_id"], "assignment_id": assignment["assignment_id"],
                "expected_revision": assignment["revision"], "active": False, "control": None},
            evaluation_run_id=self.coordinator.run_id, environment_version=self.call["environment_version"],
            connection_id=self.call["connection_id"], at=21)
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=journal["journal_id"], coordinator_id="coordinator")
        reconcile_request(self.store, journal["journal_id"], {"outcome": "ok", "value": {
            "assignment_id": assignment["assignment_id"], "revision": assignment["revision"]+1,
            "active": False, "boundary": fixtures.boundary(position, 22)}}, at=22)
        confirm_control_change(self.store, adapter_journal_id=journal["journal_id"], coordinator_id="coordinator", at=23)
        return finish_measurement(self.store, self.measurement["measurement_id"], coordinator_id="coordinator",
                                  boundary=fixtures.boundary(position, 24), at=24)

    def messages(self):
        return read_program_messages(self.store, self.f.actor, direction="outbound")

    def test_recorded_feedback_retries_keep_order_and_identity_across_cold_start(self):
        ended = self.close_measurement()
        self.feedback_delivery_phase = "queued"
        self.coordinator.advance(self.measurement["measurement_id"])
        self.coordinator.tick_channels()
        messages = self.messages()
        kinds = [item["envelope"]["payload"]["type"] for item in messages]
        self.assertEqual(kinds[-2:], ["call_feedback", "measurement_ended"])
        feedback, notice = [item["envelope"] for item in messages[-2:]]
        self.assertEqual(feedback["payload"]["data"], 9)
        self.assertEqual(self.deliveries[-1], feedback)
        self.assertNotIn(notice, self.deliveries)
        self.coordinator.project.assert_called_once()
        self.coordinator.advance(self.measurement["measurement_id"])
        self.deliveries.clear()
        self.coordinator.project.reset_mock()
        self.coordinator.tick_channels()
        self.coordinator.project.assert_not_called()
        self.assertEqual(self.deliveries, [feedback])

        self.coordinator = self.make_coordinator()
        self.feedback_delivery_phase = "sent"
        self.deliveries.clear()
        self.coordinator.tick_channels()
        self.coordinator.project.assert_called_once()
        self.assertEqual([item for item in self.deliveries if item["payload"]["type"] in
                          ("call_feedback", "measurement_ended")], [feedback, notice])
        self.assertEqual(self.messages(), messages)
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["end"], ended["end"])

    def test_late_method_receipt_is_projected_after_feedback_is_cached(self):
        self.coordinator.tick_channels()
        messages = self.messages()
        self.assertEqual(messages[-1]["envelope"]["payload"]["category"], "terminal")
        self.coordinator.project.assert_called_once()
        self.coordinator.project.reset_mock()
        self.coordinator.feedback = Mock(wraps=self.coordinator.feedback)
        self.coordinator.tick_channels()
        self.coordinator.project.assert_not_called()
        self.coordinator.feedback.assert_not_called()

        call_id, connection_id = self.call["call_id"], self.call["connection_id"]
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="inspect-late", method="inspect_call",
            params={"connection_id": connection_id, "call_id": call_id}, evaluation_run_id=self.coordinator.run_id,
            environment_version=self.call["environment_version"], connection_id=connection_id, at=19)
        reconcile_request(self.store, journal["journal_id"], {"outcome": "ok", "value": {
            "call_id": call_id, "status": "succeeded", "uncertainty": True, "uncertain_about": ["effects"],
            "result_status": "available", "result": 9}}, at=19)
        reconcile_call_request(self.store, call_id, adapter_journal_id=journal["journal_id"], coordinator_id="coordinator", at=19)
        self.coordinator.tick_channels()
        self.coordinator.project.assert_called_once()
        self.coordinator.feedback.assert_called_once()
        updated = self.messages()
        self.assertEqual(updated[:-1], messages)
        self.assertEqual(updated[-1]["sequence"], messages[-1]["sequence"] + 1)
        payload = updated[-1]["envelope"]["payload"]
        self.assertEqual(payload["type"], "call_feedback")
        self.assertEqual(payload["category"], "status")
        self.assertTrue(payload["uncertainty"])
        self.assertNotIn("data", payload)
        self.coordinator.project.reset_mock()
        self.coordinator.tick_channels()
        self.coordinator.project.assert_not_called()
        self.assertEqual(self.messages(), updated)

    def test_projection_without_outbound_message_can_be_retried(self):
        self.coordinator.project.side_effect = [True]
        self.coordinator.tick_channels()
        self.assertNotIn("call_feedback", [item["envelope"]["payload"]["type"] for item in self.messages()])
        self.coordinator.project.assert_called_once()
        self.coordinator.project.reset_mock(side_effect=True)

        self.coordinator.tick_channels()
        self.coordinator.project.assert_called_once()
        self.assertEqual(self.messages()[-1]["envelope"]["payload"]["type"], "call_feedback")

    def test_pending_final_projection_delays_notice_but_keeps_confirmed_end_boundary(self):
        ended = self.close_measurement()
        self.ready = False
        self.coordinator.advance(self.measurement["measurement_id"])
        self.coordinator.tick_channels()
        self.assertNotIn("measurement_ended", [item["envelope"]["payload"]["type"] for item in self.messages()])
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["end"], ended["end"])
        self.ready = True
        self.coordinator.tick_channels()
        self.assertEqual([item["envelope"]["payload"]["type"] for item in self.messages()][-2:], ["call_feedback", "measurement_ended"])

    def test_terminal_raw_result_does_not_skip_lost_original_submit_reply(self):
        journal_id = self.call["adapter_journal_id"]
        self.assertIsNone(lookup_request(self.store, journal_id)["terminal"])
        dispatched = []

        def dispatch(identity):
            dispatched.append(identity)
            reconcile_request(self.store, identity, {"outcome": "ok", "value": {
                "call_id": self.call["call_id"], "status": "succeeded", "uncertainty": False,
                "result_status": "available", "result": 9}})
            return lookup_request(self.store, identity)

        self.coordinator.dispatch = dispatch
        BatchMeasurementCoordinator.refresh_calls(self.coordinator, self.call["connection_id"], poll_after=False)
        self.assertIn(journal_id, dispatched)
        self.assertEqual(lookup_request(self.store, journal_id)["terminal"]["outcome"], "ok")

    def test_genuinely_later_result_can_follow_existing_end_notice(self):
        ended = self.close_measurement()
        self.coordinator.advance(self.measurement["measurement_id"])
        self.coordinator.tick_channels()
        self.assertEqual(self.messages()[-1]["envelope"]["payload"]["type"], "measurement_ended")
        result = self.f.f.record({"type": "call_result", "call_id": self.call["call_id"], "result": 9}, at=25)
        reconcile_call_records(self.store, self.call["call_id"], [result], coordinator_id="coordinator", at=26)
        self.coordinator.tick_channels()
        self.assertEqual([item["envelope"]["payload"]["type"] for item in self.messages()][-2:], ["measurement_ended", "call_feedback"])
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["end"], ended["end"])


if __name__ == "__main__":
    unittest.main()
