"""Coordinator recovery/ordering over real ledgers and explicit runtime doubles.

No provider process or isolated function is claimed here. The opt-in complete
Evaluation tests exercise those independently with the actual callback model.
"""

from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call as mock_call, patch

import test_evaluation_program_calls as fixtures
import test_evaluation_system_requests as request_fixtures
from test_batch_orchestration import FunctionDouble
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_executions import add_execution_links, prepare_execution, update_execution
from optpilot._evaluation_program_messages import append_program_message, read_program_messages
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_system_requests import current_reply_handle, ingest_system_request
from optpilot._execution_use_runtime import observe_execution_use
from optpilot._experiment_store import database
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.evaluation_ledger import read_actor, record_actor_state


class CandidateDouble:
    def __init__(self):
        self.outputs, self.deliveries = [], []

    def receive(self, actor, *, after_sequence):
        return [deepcopy(item) for item in self.outputs if item["sequence"] > after_sequence]

    def deliver(self, actor, envelope):
        self.deliveries.append((actor, deepcopy(envelope)))


class SharedSystemRoutingTest(unittest.TestCase):
    def setUp(self):
        self.fixture = request_fixtures.EvaluationSystemRequestsTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        store, run = self.fixture.store, self.fixture.f.run
        environment = self.fixture.f.fixture.environment
        host = SimpleNamespace(provider_id="scripted", deployment={})
        transport = SimpleNamespace(environment_version=environment, binding={"provider_id": "scripted", "deployment": {}})
        self.coordinator = InteractionCoordinator(store, run, environment_version=environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=CandidateDouble())
        self.coordinator.project = Mock()
        self.coordinator.senders = Mock(return_value=["interactive-sender"])

    def test_foreign_sole_candidate_keeps_request_unassigned_for_its_coordinator(self):
        peer = self.fixture.add_measurement("peer-connection", run_id="peer-run")
        begin_candidate_close(self.fixture.store, self.fixture.f.candidate_run, at=12)
        request, _ = self.fixture.request()
        self.assertEqual(request["eligible"], [peer])
        self.coordinator.route_requests("interactive-connection")
        self.assertIsNone(current_reply_handle(self.fixture.store, "system", "r1"))
        self.fixture.assign(target=peer)
        self.coordinator.route_requests("interactive-connection")
        self.coordinator.senders.assert_not_called()
        self.coordinator.project.assert_not_called()

    def test_routing_uses_target_measurements_connection(self):
        peer = self.fixture.add_measurement("other-local-connection")
        self.fixture.request()
        self.fixture.assign(target=peer)
        self.coordinator.route_requests("interactive-connection")
        self.coordinator.senders.assert_called_once_with("other-local-connection")
        self.coordinator.project.assert_called_once()


class InteractionCoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationProgramCallsTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor
        self.program = CandidateDouble()
        environment = self.f.f.f.fixture.environment
        host = SimpleNamespace(provider_id="scripted", deployment={}, session_metadata=lambda connection: {"sender_id": "interactive-sender"})
        transport = SimpleNamespace(environment_version=environment, binding={"provider_id": "scripted", "deployment": {}})
        self.coordinator = InteractionCoordinator(self.store, self.f.f.f.run, environment_version=environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=self.program)
        self.coordinator.core_sender = lambda connection: "program-core"
        self.functions = FunctionDouble(self.coordinator, True)
        self.coordinator.function = self.functions
        self.coordinator.dispatch = Mock(side_effect=lambda journal: lookup_request(self.store, journal))

    def output(self, *, identity="s1", reply_handle=None, decision="choose", value=2):
        payload = {"type": "submit_value", "submission_id": identity, "measurement_id": self.f.measurement["measurement_id"],
                   "decision": decision, "operation": "work", "value": value}
        if reply_handle is not None:
            payload["reply_handle"] = reply_handle
        self.program.outputs.append({"message_id": "out-" + str(len(self.program.outputs) + 1),
                                     "sequence": len(self.program.outputs) + 1, "payload": payload})

    def messages(self):
        return [item["envelope"]["payload"] for item in read_program_messages(self.store, self.actor, direction="outbound")]

    def test_received_identity_is_saved_before_mapping_and_crash_replays_same_intent(self):
        self.output()
        original_function = self.coordinator.function

        def function(**kwargs):
            self.assertTrue(any(item["type"] == "submission_received" for item in self.messages()))
            return original_function(**kwargs)

        self.coordinator.function = function
        self.coordinator.receive(self.actor)
        first = self.coordinator.dispatch.call_args.args[0]
        self.coordinator.receive(self.actor)
        self.assertEqual(self.coordinator.dispatch.call_args.args[0], first)
        self.assertEqual(sum(item["type"] == "submission_received" for item in self.messages()), 1)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'").fetchone()[0], 1)

    def test_interleaved_outputs_keep_original_request_data_in_real_scope_proofs(self):
        first, second = self.f.handle("J17", data=17), self.f.handle("J18", data=18)
        self.output(identity="J18", reply_handle=second)
        self.output(identity="J17", reply_handle=first)
        self.coordinator.receive(self.actor)
        scopes = [item for item in self.functions.computations if item["purpose"] == "call_scope"]
        self.assertEqual([item["input"]["request"] for item in scopes], [{"data": 18}, {"data": 17}])
        journals = [lookup_request(self.store, call.args[0]) for call in self.coordinator.dispatch.call_args_list]
        self.assertEqual([item["params"]["message"]["payload"]["request_id"] for item in journals], ["J18", "J17"])

    def test_pending_original_submit_with_no_wire_response_does_not_invent_snapshot(self):
        self.output()
        self.coordinator.receive(self.actor)
        request = lookup_request(self.store, self.coordinator.dispatch.call_args.args[0])
        self.assertIsNone(request["terminal"])
        self.assertIsNone(request["unconfirmed"])
        self.assertNotIn("call_reconciliation", request["progress"])

    def test_inbound_prefix_waits_for_pending_call_before_a_rejected_call(self):
        handle = self.f.handle()
        self.output(reply_handle=handle)
        self.output(identity="rejected", reply_handle="missing")
        self.coordinator.function = Mock(return_value={"finished_at": None})
        self.coordinator.receive(self.actor)
        self.coordinator.receive(self.actor)
        self.assertEqual(self.coordinator.function.call_count, 2)
        self.assertEqual([msg["submission_id"] for msg in self.messages() if msg["type"] == "submission_received"],
                         ["s1", "rejected"])
        self.coordinator.dispatch.assert_not_called()

        record = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=18)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=18)
        self.coordinator.receive(self.actor)
        self.coordinator.receive(self.actor)
        with patch("optpilot._interaction_coordinator.read_program_messages", wraps=read_program_messages) as read_page:
            self.coordinator.receive(self.actor)
        read_page.assert_called_once_with(self.store, self.actor, direction="inbound", after_sequence=2)
        self.coordinator.dispatch.assert_not_called()

    def test_unanswered_inspection_reuses_original_query_instead_of_accumulating_requests(self):
        self.output()
        self.coordinator.receive(self.actor)
        self.coordinator.refresh_calls("interactive-connection", poll_after=False)
        self.coordinator.refresh_calls("interactive-connection", poll_after=False)
        with database(self.store) as db:
            pending = db.execute("SELECT journal_id FROM evaluation_requests WHERE method='inspect_call' AND terminal_json IS NULL").fetchall()
        self.assertEqual(len(pending), 1)
        self.assertEqual(sum(call.args[0] == pending[0][0] for call in self.coordinator.dispatch.call_args_list), 2)

    def test_changed_submission_id_content_reports_conflict_without_new_effect(self):
        self.output()
        self.coordinator.receive(self.actor)
        self.output(value=3)
        self.coordinator.receive(self.actor)
        self.assertTrue(any(item["type"] == "interface_error" and item["code"] == "identity_conflict" for item in self.messages()))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 1)

    def test_revoked_saved_observation_is_filtered_but_revocation_preserves_sequence(self):
        handle = self.f.handle()
        observation = append_program_message(self.store, self.actor, "observation", {
            "type": "observation", "measurement_id": self.f.measurement["measurement_id"], "decision": "choose",
            "observation_id": "o1", "phase": "initial", "available": True, "data": None,
            "reply_handle": handle, "operation": "work"}, at=16)
        record = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=18)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=18)
        self.coordinator.revoke_notices(self.actor)
        self.coordinator.deliver(self.actor)
        delivered = [item for _, item in self.program.deliveries]
        self.assertNotIn("observation", [item["message_id"] for item in delivered])
        self.assertEqual(delivered[-1]["payload"]["type"], "reply_revoked")
        self.assertEqual(delivered[-1]["sequence"], observation["sequence"] + 1)

    def test_channel_service_without_an_admitted_gateway_returns_unsupported(self):
        self.program.outputs = [{"message_id": "query", "sequence": 1,
            "payload": {"type": "query_call", "query_id": "query", "call_id": "unknown"}}]
        self.coordinator.receive(self.actor)
        self.assertEqual(self.messages()[-1], {"type": "interface_error", "related_message_id": "query", "code": "unsupported"})
        self.coordinator.dispatch.assert_not_called()

    def test_ordinary_delivery_stops_revisiting_confirmed_messages_and_recovers_receipts(self):
        messages = read_program_messages(self.store, self.actor, direction="outbound")
        confirmed = False

        def deliver(actor, envelope):
            return {"message_id": envelope["message_id"], "sequence": envelope["sequence"],
                    "phase": "sent" if confirmed else "queued"}

        self.program.deliver = Mock(side_effect=deliver)
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.coordinator._sent_messages, set())
        confirmed = True
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.program.deliver.call_count, len(messages) * 2)
        with patch("optpilot._interaction_coordinator.read_program_messages", wraps=read_program_messages) as read_page:
            self.coordinator.deliver(self.actor)
        read_page.assert_called_once_with(self.store, self.actor, direction="outbound", after_sequence=messages[-1]["sequence"])
        self.assertEqual(self.program.deliver.call_count, len(messages) * 2)
        # This cache is expendable. A controller restart can query the original
        # provider receipts once, with no second ordinary pipe write.
        self.coordinator._sent_messages = set()
        self.coordinator._outbound_sent_through = {}
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.program.deliver.call_count, len(messages) * 3)
        appended = append_program_message(self.store, self.actor, "new-after-sent", {
            "type": "interface_error", "related_message_id": "new-request", "code": "unsupported"})
        self.program.deliver.reset_mock()
        self.coordinator.deliver(self.actor)
        self.program.deliver.assert_called_once_with(self.actor, appended["envelope"])

    def test_ordinary_delivery_revisits_an_unconfirmed_message_before_a_confirmed_one(self):
        first, following = read_program_messages(self.store, self.actor, direction="outbound")
        queued = True

        def deliver(actor, envelope):
            return {"message_id": envelope["message_id"], "sequence": envelope["sequence"],
                    "phase": "queued" if queued and envelope == first["envelope"] else "sent"}

        self.program.deliver = Mock(side_effect=deliver)
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.program.deliver.call_args_list, [mock_call(self.actor, message["envelope"])
                                                               for message in (first, following)])
        self.program.deliver.reset_mock()
        queued = False
        self.coordinator.deliver(self.actor)
        self.program.deliver.assert_called_once_with(self.actor, first["envelope"])
        with patch("optpilot._interaction_coordinator.read_program_messages", wraps=read_program_messages) as read_page:
            self.coordinator.deliver(self.actor)
        read_page.assert_called_once_with(self.store, self.actor, direction="outbound", after_sequence=following["sequence"])

    def test_ordinary_delivery_does_not_cache_unconfirmed_or_mismatched_receipts(self):
        self.program.deliver = Mock(return_value={"message_id": "another", "sequence": 1, "phase": "sent"})
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.coordinator._sent_messages, set())
        self.program.deliver.side_effect = lambda actor, envelope: {
            "message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "unconfirmed"}
        self.coordinator.deliver(self.actor)
        self.assertEqual(self.coordinator._sent_messages, set())

    def test_resume_without_an_admitted_gateway_returns_unsupported(self):
        self.program.outputs = [{"message_id": "resume", "sequence": 1,
            "payload": {"type": "resume", "after_sequence": 0}}]
        self.coordinator.deliver = Mock()
        self.coordinator.receive(self.actor)
        self.assertEqual(self.messages()[-1], {"type": "interface_error", "related_message_id": "resume", "code": "unsupported"})
        self.coordinator.deliver.assert_not_called()
        self.coordinator.dispatch.assert_not_called()

    def test_service_waits_for_permission_before_dispatching_native_request(self):
        gateway = Mock()
        gateway.advance.return_value = {"journal_id": "service", "terminal": None,
                                        "adapter_journal_id": None, "resume": None}
        self.coordinator.candidate_services = gateway
        self.assertFalse(self.coordinator.progress_service(self.actor, "query"))
        self.coordinator.dispatch.assert_not_called()
        gateway.advance.assert_called_once_with(self.actor, "query")

    def test_service_dispatches_returned_original_intent_then_reconciles(self):
        gateway = Mock()
        gateway.advance.side_effect = [
            {"journal_id": "service", "terminal": None, "adapter_journal_id": "original-query", "resume": None},
            {"journal_id": "service", "terminal": {"outcome": "ok"}, "adapter_journal_id": "original-query", "resume": None},
        ]
        self.coordinator.candidate_services = gateway
        self.coordinator.dispatch = Mock()
        self.assertTrue(self.coordinator.progress_service(self.actor, "query"))
        self.coordinator.dispatch.assert_called_once_with("original-query")
        self.assertEqual(gateway.advance.call_count, 2)

    def test_resume_uses_new_attempt_and_does_not_ack_an_ordinary_delivery(self):
        originals = read_program_messages(self.store, self.actor, direction="outbound")
        original, following = (item["envelope"] for item in originals[:2])
        sequence = original["sequence"]
        gateway = Mock()
        pending = {"journal_id": "resume-service", "terminal": None, "adapter_journal_id": None,
                   "resume": {"cursor": sequence - 1, "upper_sequence": following["sequence"]}}
        gateway.advance.return_value = pending
        gateway.replay_page.return_value = [{"message_id": original["message_id"], "sequence": sequence,
                                            "replay_id": "new-attempt", "envelope": {"untrusted": "ignored"}},
                                           {"message_id": following["message_id"], "sequence": following["sequence"],
                                            "replay_id": "following-attempt"}]
        gateway.ack_replay.return_value = pending
        receipt = {"replay_id": "new-attempt", "message_id": original["message_id"], "sequence": sequence, "phase": "queued"}
        self.program.replay = Mock(return_value=receipt)
        self.coordinator.candidate_services = gateway
        self.coordinator._sent_messages.add((self.actor, original["message_id"]))
        self.assertFalse(self.coordinator.progress_service(self.actor, "resume"))
        self.assertEqual(self.program.replay.call_args_list,
                         [mock_call(self.actor, original, replay_id="new-attempt")] * 2)
        self.assertEqual(self.program.deliveries, [])
        self.assertEqual(gateway.ack_replay.call_args_list,
                         [mock_call("resume-service", sequence, delivery_receipt=receipt)] * 2)
        gateway.replay_page.assert_called_once_with("resume-service", limit=16)

    def test_resume_confirms_queued_or_sending_with_one_same_attempt_recheck(self):
        original = read_program_messages(self.store, self.actor, direction="outbound")[0]["envelope"]
        sequence = original["sequence"]
        pending = {"journal_id": "resume-service", "terminal": None, "adapter_journal_id": None,
                   "resume": {"cursor": sequence - 1, "upper_sequence": sequence}}
        complete = {**pending, "terminal": {"outcome": "ok"},
                    "resume": {"cursor": sequence, "upper_sequence": sequence}}
        for phase in ("queued", "sending"):
            with self.subTest(phase=phase):
                gateway = Mock()
                gateway.advance.return_value = pending
                gateway.replay_page.return_value = [{"message_id": original["message_id"], "sequence": sequence,
                                                    "replay_id": "attempt"}]
                gateway.ack_replay.side_effect = [pending, complete]
                first = {"replay_id": "attempt", "message_id": original["message_id"], "sequence": sequence, "phase": phase}
                sent = {**first, "phase": "sent"}
                self.program.replay = Mock(side_effect=[first, sent])
                self.coordinator.candidate_services = gateway
                self.assertTrue(self.coordinator.progress_service(self.actor, "resume"))
                self.assertEqual(self.program.replay.call_args_list,
                                 [mock_call(self.actor, original, replay_id="attempt")] * 2)
                self.assertEqual(gateway.ack_replay.call_args_list, [
                    mock_call("resume-service", sequence, delivery_receipt=first),
                    mock_call("resume-service", sequence, delivery_receipt=sent)])

    def test_resume_rechecks_revocation_between_queued_receipt_and_confirmation(self):
        handle = self.f.handle()
        envelope = append_program_message(self.store, self.actor, "observation", {
            "type": "observation", "measurement_id": self.f.measurement["measurement_id"], "decision": "choose",
            "observation_id": "o1", "phase": "initial", "available": True, "data": 17,
            "reply_handle": handle, "operation": "work"}, at=16)["envelope"]
        sequence = envelope["sequence"]
        pending = {"journal_id": "resume-service", "terminal": None, "adapter_journal_id": None,
                   "resume": {"cursor": sequence - 1, "upper_sequence": sequence}}
        queued = {"replay_id": "attempt", "message_id": "observation", "sequence": sequence, "phase": "queued"}
        gateway = Mock()
        gateway.advance.return_value = pending
        gateway.replay_page.return_value = [{"message_id": "observation", "sequence": sequence, "replay_id": "attempt"}]
        gateway.ack_replay.side_effect = [pending, {**pending, "terminal": {"outcome": "ok"},
            "resume": {"cursor": sequence, "upper_sequence": sequence}}]

        def replay(actor, original, *, replay_id):
            revoked = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=18)
            ingest_system_request(self.store, revoked, coordinator_id="coordinator", at=18)
            return queued

        self.program.replay = Mock(side_effect=replay)
        self.coordinator.candidate_services = gateway
        self.assertTrue(self.coordinator.progress_service(self.actor, "resume"))
        self.program.replay.assert_called_once_with(self.actor, envelope, replay_id="attempt")
        self.assertEqual(gateway.ack_replay.call_args_list, [
            mock_call("resume-service", sequence, delivery_receipt=queued),
            mock_call("resume-service", sequence, delivery_receipt=None)])

    def test_resume_yields_after_sixteen_messages_and_continues_original_range(self):
        originals = read_program_messages(self.store, self.actor, direction="outbound")
        for index in range(len(originals) + 1, 18):
            append_program_message(self.store, self.actor, "page-message-" + str(index), {
                "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"})
        originals = read_program_messages(self.store, self.actor, direction="outbound")
        rows = [{"message_id": item["message_id"], "sequence": item["sequence"],
                 "replay_id": "attempt-" + item["message_id"]} for item in originals]
        cursor = 0

        def view():
            return {"journal_id": "resume-service", "terminal": {"outcome": "ok"} if cursor == 17 else None,
                    "adapter_journal_id": None, "resume": {"cursor": cursor, "upper_sequence": 17}}

        def acknowledge(journal, sequence, *, delivery_receipt):
            nonlocal cursor
            self.assertEqual(sequence, cursor + 1)
            self.assertEqual(delivery_receipt["phase"], "sent")
            cursor = sequence
            return view()

        gateway = Mock()
        gateway.advance.side_effect = lambda actor, message: view()
        gateway.replay_page.side_effect = lambda journal, *, limit: rows[cursor:cursor + limit]
        gateway.ack_replay.side_effect = acknowledge
        self.program.replay = Mock(side_effect=lambda actor, envelope, *, replay_id: {
            "replay_id": replay_id, "message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "sent"})
        self.coordinator.candidate_services = gateway
        self.assertFalse(self.coordinator.progress_service(self.actor, "resume"))
        self.assertEqual(cursor, 16)
        self.assertEqual(self.program.replay.call_count, 16)
        self.assertEqual([call.args[1]["sequence"] for call in self.program.replay.call_args_list], list(range(1, 17)))
        self.assertTrue(self.coordinator.progress_service(self.actor, "resume"))
        self.assertEqual(cursor, 17)
        self.assertEqual(self.program.replay.call_count, 17)
        self.assertEqual(gateway.replay_page.call_args_list, [mock_call("resume-service", limit=16)] * 2)

    def test_resume_filters_revoked_envelope_again_immediately_before_delivery(self):
        handle = self.f.handle()
        envelope = append_program_message(self.store, self.actor, "observation", {
            "type": "observation", "measurement_id": self.f.measurement["measurement_id"], "decision": "choose",
            "observation_id": "o1", "phase": "initial", "available": True, "data": 17,
            "reply_handle": handle, "operation": "work"}, at=16)
        revoked = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=18)
        ingest_system_request(self.store, revoked, coordinator_id="coordinator", at=18)
        gateway = Mock()
        pending = {"journal_id": "resume-service", "terminal": None, "adapter_journal_id": None,
                   "resume": {"cursor": envelope["sequence"] - 1, "upper_sequence": envelope["sequence"]}}
        gateway.advance.return_value = pending
        gateway.replay_page.return_value = [{"message_id": "observation", "sequence": envelope["sequence"],
                                            "replay_id": "attempt", "envelope": envelope}]
        gateway.ack_replay.return_value = {**pending, "terminal": {"outcome": "ok"},
                                          "resume": {"cursor": envelope["sequence"], "upper_sequence": envelope["sequence"]}}
        self.program.replay = Mock()
        self.coordinator.candidate_services = gateway
        self.assertTrue(self.coordinator.progress_service(self.actor, "resume"))
        self.program.replay.assert_not_called()
        gateway.ack_replay.assert_called_once_with("resume-service", envelope["sequence"], delivery_receipt=None)

    def test_resume_transport_failure_leaves_attempt_unacknowledged(self):
        original = read_program_messages(self.store, self.actor, direction="outbound")[0]["envelope"]
        gateway = Mock()
        gateway.advance.return_value = {"journal_id": "resume-service", "terminal": None, "adapter_journal_id": None,
                                       "resume": {"cursor": 0, "upper_sequence": original["sequence"]}}
        gateway.replay_page.return_value = [{"message_id": original["message_id"], "sequence": original["sequence"],
                                            "replay_id": "attempt", "envelope": original}]
        self.program.replay = Mock(side_effect=TimeoutError("provider unavailable"))
        self.coordinator.candidate_services = gateway
        self.assertFalse(self.coordinator.progress_service(self.actor, "resume"))
        gateway.ack_replay.assert_not_called()

    def test_channel_tick_recovers_admitted_active_actor_before_receiving(self):
        events = []
        self.program.ensure = lambda actor: events.append(("ensure", actor))
        self.program.observe = lambda actor, **kw: events.append(("observe", actor, kw))
        self.coordinator.receive = lambda actor: events.append(("receive", actor))
        self.coordinator.refresh_calls = Mock()
        self.coordinator.route_requests = Mock()
        self.coordinator.tick_channels()
        self.assertEqual(events[:2], [("ensure", self.actor), ("receive", self.actor)])
        self.assertFalse(any(item[0] == "observe" for item in events))

    def test_channel_tick_confirms_candidate_end_before_processing_its_final_output(self):
        execution = prepare_execution(self.store, submission_id="candidate-program:" + self.actor,
            backend_binding={"adapter": self.f.f.f.fixture.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "candidate-double", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}},
            input={}, prepared={"ready": True, "issues": [], "versions": [], "estimates": {}, "request": {}},
            links=[{"kind": "evaluation_run", "id": self.coordinator.run_id}, {"kind": "program_run", "id": self.actor}])
        execution_id = execution["execution_id"]
        observations = iter(("running", "succeeded"))

        def ensure(actor):
            self.assertEqual(actor, self.actor)
            status = next(observations)
            saved = update_execution(self.store, execution_id, state={"status": status, "uncertainty": False,
                "backend_execution_id": "original-native", "native": None})
            record_actor_state(self.store, actor, {"status": status, "uncertainty": False,
                "execution_ids": [execution_id], "candidates": None})
            return saved

        # The program exits after the measurement observes it running, leaving
        # an unread, well-formed submission on its original output channel.
        self.program.ensure = ensure
        self.program.measurement_use = Mock()
        self.coordinator.refresh_calls = Mock()
        self.coordinator.route_requests = Mock()
        self.output()
        InteractionProcedureServices(self.coordinator).tick()

        with database(self.store) as db:
            call_id = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (self.actor,)).fetchone()[0]
        call = read_call(self.store, call_id)
        self.assertEqual(call["state"]["status"], "rejected")
        self.assertEqual(call["state"]["error"]["code"], "reply_permission_revoked")
        self.assertIsNone(call["adapter_journal_id"])

    def test_joined_binding_shares_fresh_channel_observation_and_still_detects_end(self):
        execution = prepare_execution(self.store, submission_id="candidate-program:" + self.actor,
            backend_binding={"adapter": self.f.f.f.fixture.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "candidate-double", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}},
            input={}, prepared={"ready": True, "issues": [], "versions": [], "estimates": {}, "request": {}},
            links=[{"kind": "evaluation_run", "id": self.coordinator.run_id}, {"kind": "program_run", "id": self.actor}])
        execution_id = execution["execution_id"]
        observations = iter([("running", False), ("running", False), ("running", True),
                             ("running", False), ("running", False), ("succeeded", False)])

        def ensure(actor):
            self.assertEqual(actor, self.actor)
            status, uncertainty = next(observations)
            saved = update_execution(self.store, execution_id, state={"status": status, "uncertainty": uncertainty,
                "backend_execution_id": "original-native", "native": None})
            record_actor_state(self.store, actor, {"status": status, "uncertainty": uncertainty,
                "execution_ids": [execution_id], "candidates": None})
            return saved

        def measurement_use(actor, identity):
            self.assertEqual(actor, self.actor)
            add_execution_links(self.store, execution_id, [{"kind": "measurement", "id": identity}])
            return observe_execution_use(self.store, [identity], execution_id)

        self.program.ensure = Mock(side_effect=ensure)
        self.program.measurement_use = Mock(side_effect=measurement_use)
        self.coordinator.refresh_calls = Mock()
        self.coordinator.route_requests = Mock()
        services = InteractionProcedureServices(self.coordinator)
        identity = self.f.measurement["measurement_id"]
        services.tick()
        self.assertEqual(self.program.ensure.call_count, 2)
        self.program.measurement_use.assert_called_once_with(self.actor, identity)
        original_use = read_measurement(self.store, identity)["execution_use"]
        self.assertTrue(original_use)
        # The joined binding observes the candidate once on the next tick.
        # An uncertain result must force the original two checks next time.
        services.tick()
        self.assertEqual(self.program.ensure.call_count, 3)
        services.tick()
        self.assertEqual(self.program.ensure.call_count, 5)
        self.program.measurement_use.assert_called_once_with(self.actor, identity)
        self.assertEqual(read_measurement(self.store, identity)["execution_use"], original_use)
        self.output()
        services.tick()
        self.assertEqual(self.program.ensure.call_count, 6)
        self.assertEqual(read_measurement(self.store, identity)["status"], "closing")
        with database(self.store) as db:
            call_id = db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (self.actor,)).fetchone()[0]
        call = read_call(self.store, call_id)
        self.assertEqual(call["state"]["status"], "rejected")
        self.assertEqual(call["state"]["error"]["code"], "reply_permission_revoked")
        self.assertIsNone(call["adapter_journal_id"])

    def test_channel_tick_cancels_closing_actor_without_starting_it(self):
        begin_candidate_close(self.store, read_actor(self.store, self.actor)["candidate_run_id"])
        self.program.ensure, self.program.observe = Mock(), Mock()
        self.coordinator.receive = Mock()
        self.coordinator.refresh_calls = Mock()
        self.coordinator.route_requests = Mock()
        self.coordinator.tick_channels()
        self.program.ensure.assert_not_called()
        self.program.observe.assert_called_once_with(self.actor, cancel=True)


class InteractionStartupClosureTest(unittest.TestCase):
    """Real post-context ledgers; execution observations are explicit doubles."""

    def coordinator(self):
        fixture = request_fixtures.EvaluationSystemRequestsTest()

        def before_join(store, actor, identity, payload, **kwargs):
            if payload["type"] == "measurement_started":
                return None
            return append_program_message(store, actor, identity, payload, **kwargs)

        # Retain the valid boundary after context commit and before the first
        # measurement notice; no existing message is deleted or rewritten.
        with patch.object(request_fixtures, "append_program_message", side_effect=before_join):
            fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        host = SimpleNamespace(provider_id="scripted", deployment={})
        transport = SimpleNamespace(environment_version=fixture.f.fixture.environment,
                                    binding={"provider_id": "scripted", "deployment": {}})
        candidates = SimpleNamespace(ensure=Mock(return_value={"execution_id": "original",
            "state": {"status": "running", "uncertainty": False}}), measurement_use=Mock())
        coordinator = InteractionCoordinator(fixture.store, fixture.f.run,
            environment_version=fixture.f.fixture.environment, coordinator_id="coordinator",
            host=host, transport=transport, function_backend=None, candidates=candidates)
        return fixture, coordinator

    def test_pending_close_before_first_join_keeps_cancelling_without_new_delivery(self):
        for during_ensure in (False, True):
            with self.subTest(during_ensure=during_ensure):
                fixture, coordinator = self.coordinator()
                candidate = read_actor(fixture.store, fixture.actor)["candidate_run_id"]
                if not during_ensure:
                    begin_candidate_close(fixture.store, candidate)

                def pending(actor):
                    if during_ensure:
                        begin_candidate_close(fixture.store, candidate)
                    return {"execution_id": "original", "state": {"status": "running", "uncertainty": True}}

                coordinator.candidates.ensure.side_effect = pending
                for _ in range(2):
                    measurement = coordinator.advance(fixture.measurement["measurement_id"])
                    self.assertEqual(measurement["status"], "running")
                messages = read_program_messages(fixture.store, fixture.actor, direction="outbound")
                self.assertEqual([item["envelope"]["payload"]["type"] for item in messages], ["program_started"])
                self.assertEqual(coordinator.candidates.ensure.call_count, 2)
                coordinator.candidates.measurement_use.assert_not_called()
                coordinator.candidates.ensure.side_effect = None
                coordinator.candidates.ensure.return_value = {"execution_id": "original",
                    "state": {"status": "cancelled", "uncertainty": False}}
                self.assertEqual(coordinator.advance(fixture.measurement["measurement_id"])["status"], "closing")

    def test_active_first_join_still_uses_saved_context_and_replays_one_notice(self):
        fixture, coordinator = self.coordinator()
        for _ in range(2):
            coordinator.advance(fixture.measurement["measurement_id"])
        messages = read_program_messages(fixture.store, fixture.actor, direction="outbound")
        self.assertEqual([item["envelope"]["payload"]["type"] for item in messages],
                         ["program_started", "measurement_started"])
        self.assertEqual(messages[-1]["envelope"]["payload"]["context"], None)
        coordinator.candidates.measurement_use.assert_called_once_with(fixture.actor, fixture.measurement["measurement_id"])
        self.assertEqual(coordinator.candidates.ensure.call_count, 2)

    def test_measurement_start_cache_is_rebuilt_only_after_original_use_commits(self):
        fixture, coordinator = self.coordinator()
        identity = fixture.measurement["measurement_id"]
        coordinator.candidates.measurement_use.side_effect = TimeoutError("interrupted before use")
        with self.assertRaises(TimeoutError):
            coordinator.advance(identity)
        coordinator.candidates.measurement_use.side_effect = None
        coordinator.advance(identity)
        coordinator.advance(identity)
        self.assertEqual(coordinator.candidates.measurement_use.call_count, 2)
        messages = read_program_messages(fixture.store, fixture.actor, direction="outbound")
        self.assertEqual([item["envelope"]["payload"]["type"] for item in messages],
                         ["program_started", "measurement_started"])


if __name__ == "__main__":
    unittest.main()
