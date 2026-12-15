"""Coordinator regressions with real ledger transactions and explicit doubles.

These are orchestration tests, not process, isolation or end-to-end tests. The
scripted transport stands in for validated Adapter replies; FunctionRef outputs
are admitted through the real computation ledger without executing a program.
"""

from concurrent.futures import Future
from contextlib import contextmanager
from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_evaluation_call_updates as call_fixture
import test_evaluation_measurements as measurement_fixture
import test_evaluation_schedules as schedule_fixture
from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._batch_services import BatchProcedureServices
from optpilot._content_identity import request_digest
from optpilot._evaluation_call_updates import link_call_executions
from optpilot._evaluation_calls import admit_value_submission, read_call
from optpilot._evaluation_computations import admit_computation, finish_computation, read_computation, record_computation_attempt
from optpilot._evaluation_executions import prepare_execution, read_execution, update_execution
from optpilot._evaluation_measurements import (
    bind_context_computation, read_measurement, request_measurement_close,
)
from optpilot._evaluation_records import EvidenceError, close_connection, read_connection, register_message_stream
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._evaluation_schedules import admit_scheduled_computation, read_schedule_state
from optpilot._experiment_store import database, encode, transaction
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot.evaluation_ledger import admit_candidate, read_actor, read_candidate_run, read_evaluation


class HostDouble:
    provider_id = "scripted-provider"
    deployment = {"test": "batch-orchestration"}

    def __init__(self):
        self.receipts = []
        self.lose_next_ack = False

    def session_metadata(self, connection_id):
        return {"sender_id": "adapter"}

    def acknowledge(self, receipt):
        if self.lose_next_ack:
            self.lose_next_ack = False
            raise RuntimeError("injected controller loss after ingestion commit")
        self.receipts.append(deepcopy(receipt))


class TransportDouble:
    """Scripted replies, with the private receipt a real transport would save."""

    def __init__(self, store, environment_version, host):
        self.store, self.environment_version = store, environment_version
        self.binding = {"provider_id": host.provider_id, "deployment": host.deployment}
        self.requests, self.poll_messages, self.offsets = [], [], {}
        self.control_outcome = "rejected"
        self.inspect_snapshot = None

    def submit(self, journal_id, *, timeout):
        request = lookup_request(self.store, journal_id)
        self.requests.append(request)
        if request["method"] == "poll":
            connection_id = request["connection_id"]
            messages = self.poll_messages.pop(0) if self.poll_messages else []
            offset = self.offsets.get(connection_id, 0) + len(messages)
            self.offsets[connection_id] = offset
            with database(self.store) as db:
                position = db.execute("""SELECT s.last_position FROM evaluation_systems s
                    JOIN evaluation_connections c USING(system_id) WHERE c.connection_id=?""", (connection_id,)).fetchone()[0]
            result = {"outcome": "ok", "value": {"messages": messages,
                "cursor": f"batch:{self.binding['provider_id']}:{connection_id}:{offset}", "gap": False,
                "boundary": measurement_fixture.boundary(position, request["accepted_at"], None)}}
        elif request["method"] == "set_access":
            result = {"outcome": self.control_outcome, "error": {
                "code": "control_rejected", "message": "Scripted acquisition refusal.", "details": None}}
        elif request["method"] == "close":
            result = {"outcome": "unconfirmed", "error": {
                "code": "closing", "message": "Scripted closure remains pending.", "details": None}}
        elif request["method"] == "inspect_call" and self.inspect_snapshot is not None:
            result = {"outcome": "ok", "value": self.inspect_snapshot}
        else:
            raise AssertionError(f"Unexpected Adapter method: {request['method']}")
        reconcile_request(self.store, journal_id, result)
        # This is explicitly a transport double, not a claim of wire validation.
        # Keeping its exact receipt lets the real committed-prefix builder run.
        with database(self.store) as db, transaction(db):
            progress = json.loads(db.execute("SELECT progress_json FROM evaluation_requests WHERE journal_id=?",
                                            (journal_id,)).fetchone()[0])
            progress["adapter_transport"] = {"binding": self.binding, "received": {"result_digest": request_digest(result)}}
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), journal_id))
        future = Future()
        future.set_result(lookup_request(self.store, journal_id))
        return future


class FunctionDouble:
    """Record a supplied output, retaining the coordinator's real source read."""

    def __init__(self, coordinator, output):
        self.coordinator, self.output, self.computations = coordinator, output, []

    def __call__(self, *, cause, purpose, owner, pointer, input_factory, journal_id=None, source_measurement_id=None):
        value = input_factory()  # Missing required Sources must fail before admission.
        computation = admit_computation(self.coordinator.store, self.coordinator.run_id,
            purpose=purpose, owner_version=owner, function_pointer=pointer, cause_key=cause,
            input=value, resolution={}, cause_journal_id=journal_id, source_measurement_id=source_measurement_id)
        computation = finish_computation(self.coordinator.store, computation["computation_id"], output=self.output)
        self.computations.append(computation)
        return computation


class ProcedureBackendDouble:
    def __init__(self, *, status, uncertainty=False):
        self.status, self.uncertainty = status, uncertainty
        self.inspections = []

    def inspect(self, submission_id, backend_execution_id):
        self.inspections.append((submission_id, backend_execution_id))
        return {"status": self.status, "uncertainty": self.uncertainty,
                "backend_execution_id": "native-procedure", "native": {"exit_code": 0}}

    def results(self, backend_execution_id):
        if self.uncertainty:
            return {"status": "pending", "usage": [], "issues": []}
        return {"status": "available", "value": {"exit_code": 0, "stderr": ""}, "usage": [], "issues": []}


class BatchOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.f = measurement_fixture.EvaluationMeasurementTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.connection = "connection"

    def coordinator(self, fixture=None):
        fixture = fixture or self.f
        host = HostDouble()
        transport = TransportDouble(fixture.store, fixture.fixture.environment, host)
        coordinator = BatchMeasurementCoordinator(fixture.store, fixture.run,
            environment_version=fixture.fixture.environment, coordinator_id="coordinator",
            host=host, transport=transport, function_backend=None)
        return coordinator

    def source_variant(self, slot):
        """Register a fresh fixed dependency graph; never mutate saved definitions."""
        required = {"sensor": {"kind": "events", "name": "sensor", "take": "latest",
                               "window": "system", "missing": "error"}}
        task = deepcopy(self.f.task_doc)
        if slot == "context":
            task["spec"]["context"]["sources"] = required
        self.f.task = self.f.save(task, "source-task")
        instance = deepcopy(self.f.instance_doc)
        instance["spec"]["task"] = self.f.task
        if slot == "initial_check":
            instance["spec"]["background"]["checks"] = [{"sources": required, "compute": self.f.function}]
        self.f.instance = self.f.save(instance, "source-instance")
        candidate = deepcopy(self.f.candidate_doc)
        candidate["spec"]["implementations"][0]["task"] = self.f.task
        self.f.candidate = self.f.save(candidate, "source-candidate")
        evaluation = deepcopy(self.f.evaluation_doc)
        evaluation["spec"].update(instances=[self.f.instance], participants={"participant": self.f.candidate},
            assignments=[{"participant": "participant", "instances": [self.f.instance]}])
        self.f.evaluation = self.f.save(evaluation, "source-evaluation")
        self.f.run = self.f.fixture.launch("source-run", self.f.evaluation)
        self.f.procedure = read_evaluation(self.store, self.f.run)["procedure_run_id"]
        self.f.candidate_run = admit_candidate(self.store, self.f.run, "participant", self.f.candidate, self.f.task, at=3)["id"]
        self.connection = "source-connection"
        self.f.fixture.open(self.connection, system="source-system", run=self.f.run)

    def streams(self, coordinator):
        for sender in coordinator.senders(self.connection):
            register_message_stream(self.store, connection_id=self.connection, sender_id=sender,
                                    coordinator_id="coordinator", at=5)

    def measurement(self, *, running=False):
        measurement = self.f.admit(self.f.request(connection_id=self.connection))
        self.f.confirm(self.f.control(measurement, True))
        return self.f.start(measurement) if running else read_measurement(self.store, measurement["measurement_id"])

    def assert_failed_with_evidence(self, measurement):
        self.assertEqual(measurement["status"], "closing")
        self.assertEqual(measurement["closing_reason"], "failed")
        issues = [self.f.issue(identity) for identity in measurement["issues"]]
        failures = [item for item in issues if item["kind"] == "batch_measurement_failure"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["evidence"]["measurement_id"], measurement["measurement_id"])
        return failures[0]["evidence"]

    def test_poll_after_commit_crash_reconciles_previous_raw_records_on_empty_next_poll(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        coordinator = self.coordinator(fixture.fixture)
        coordinator.transport.poll_messages = [[{
            "message_id": "durable-call-result", "sender_id": "adapter", "system_id": "system", "sequence": 1,
            "system_time": None, "payload": {"type": "call_result", "call_id": fixture.call_id, "result": 7},
        }], []]
        coordinator.host.lose_next_ack = True
        with self.assertRaisesRegex(RuntimeError, "after ingestion commit"):
            coordinator.poll("connection")
        first = coordinator.transport.requests[0]
        receipt = lookup_request(fixture.store, first["journal_id"])["progress"]["record_ingestion"]
        retained = receipt["record_ids"][0]
        self.assertNotIn(retained, read_call(fixture.store, fixture.call_id)["record_ids"])
        self.assertEqual(coordinator.host.receipts, [])

        cut = coordinator.poll("connection")
        second = coordinator.transport.requests[1]
        self.assertNotEqual(first["journal_id"], second["journal_id"])
        self.assertEqual(second["params"]["after"], receipt["cursor"])
        self.assertEqual(lookup_request(fixture.store, second["journal_id"])["progress"]["record_ingestion"]["record_ids"], [])
        call = read_call(fixture.store, fixture.call_id)
        self.assertEqual(call["state"]["status"], "succeeded")
        self.assertEqual(call["state"]["result"], 7)
        self.assertEqual(call["record_ids"].count(retained), 1)
        self.assertEqual(coordinator.host.receipts[0]["messages"][0]["message_id"], "durable-call-result")
        self.assertEqual(cut["position"], receipt["ingestion_boundary"]["position"])
        coordinator.poll("connection")
        self.assertEqual(read_call(fixture.store, fixture.call_id)["record_ids"].count(retained), 1)

    def close_connection(self, coordinator, *, disconnected=True, terminated=False):
        request = coordinator.adapter_request("close", {"connection_id": "connection", "action": "terminate"},
                                               connection="connection")
        reconcile_request(coordinator.store, request["journal_id"], {"outcome": "ok", "value": {
            "disconnected": disconnected, "terminated": terminated}})
        return close_connection(coordinator.store, close_journal_id=request["journal_id"], coordinator_id="coordinator")

    def test_closed_connection_without_saved_poll_admits_no_new_read(self):
        coordinator = self.coordinator()
        measurement = self.measurement(running=True)
        identity = measurement["measurement_id"]
        request_measurement_close(self.store, identity, "cancelled", at=11, coordinator_id="coordinator")
        self.f.confirm(self.f.control(measurement, False))
        self.close_connection(coordinator)
        for _ in range(2):
            self.assertIsNone(coordinator.poll("connection"))
            current = coordinator.advance(identity)
            self.assertEqual(current["status"], "closing")
            self.assertIsNone(current["end"])
        self.assertEqual(coordinator.transport.requests, [])
        self.assertEqual(coordinator.host.receipts, [])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_requests WHERE method='poll'").fetchone()[0], 0)

    def test_terminated_connection_replays_only_the_original_observation(self):
        coordinator = self.coordinator()
        original = coordinator.poll("connection")
        journal = coordinator.transport.requests[0]["journal_id"]
        saved = lookup_request(self.store, journal)
        connection = self.close_connection(coordinator, disconnected=False, terminated=True)
        self.assertIsNone(connection["disconnected_at"])
        self.assertIsNotNone(connection["termination_confirmed_at"])
        self.assertEqual(coordinator.poll("connection"), original)
        self.assertEqual(coordinator.poll("connection"), original)
        self.assertEqual(len(coordinator.transport.requests), 1)
        self.assertEqual(lookup_request(self.store, journal), saved)
        self.assertEqual({receipt["receipt_id"] for receipt in coordinator.host.receipts}, {journal})

    def test_closed_connection_recovers_poll_admitted_before_disconnect(self):
        coordinator = self.coordinator()
        original = coordinator.adapter_request("poll", {"connection_id": "connection", "after": None, "limit": 100},
                                                connection="connection")
        connection = self.close_connection(coordinator)
        boundary = coordinator.poll("connection")
        recovered = lookup_request(self.store, original["journal_id"])
        self.assertLess(original["accepted_at"], connection["disconnected_at"])
        self.assertGreater(recovered["terminal_at"], connection["disconnected_at"])
        self.assertEqual(boundary, recovered["progress"]["record_ingestion"]["ingestion_boundary"])
        self.assertEqual([request["journal_id"] for request in coordinator.transport.requests], [original["journal_id"]])
        self.assertEqual(coordinator.poll("connection"), boundary)
        self.assertEqual(len(coordinator.transport.requests), 1)

    def test_closed_connection_replays_ingested_poll_after_lost_ack_and_reconciles_calls(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        coordinator = self.coordinator(fixture.fixture)
        coordinator.transport.poll_messages = [[{
            "message_id": "durable-closed-call-result", "sender_id": "adapter", "system_id": "system", "sequence": 1,
            "system_time": None, "payload": {"type": "call_result", "call_id": fixture.call_id, "result": 7},
        }]]
        coordinator.host.lose_next_ack = True
        with self.assertRaisesRegex(RuntimeError, "after ingestion commit"):
            coordinator.poll("connection")
        journal = coordinator.transport.requests[0]["journal_id"]
        saved = lookup_request(fixture.store, journal)
        receipt = saved["progress"]["record_ingestion"]
        retained = receipt["record_ids"][0]
        self.assertNotIn(retained, read_call(fixture.store, fixture.call_id)["record_ids"])
        connection = self.close_connection(coordinator)
        for _ in range(2):
            self.assertEqual(coordinator.poll("connection"), receipt["ingestion_boundary"])
        self.assertEqual(len(coordinator.transport.requests), 1)
        self.assertEqual(lookup_request(fixture.store, journal), saved)
        self.assertEqual(read_connection(fixture.store, "connection"), connection)
        current = read_call(fixture.store, fixture.call_id)
        self.assertEqual(current["state"]["status"], "succeeded")
        self.assertEqual(current["state"]["result"], 7)
        self.assertEqual(current["record_ids"].count(retained), 1)
        self.assertEqual({item["receipt_id"] for item in coordinator.host.receipts}, {journal})

    def test_original_poll_admitted_after_disconnect_still_fails_closed(self):
        coordinator = self.coordinator()
        self.close_connection(coordinator)
        invalid = coordinator.adapter_request("poll", {"connection_id": "connection", "after": None, "limit": 100},
                                               connection="connection")
        coordinator.dispatch(invalid["journal_id"])
        saved = lookup_request(self.store, invalid["journal_id"])
        with self.assertRaisesRegex(EvidenceError, "accepted after this connection was disconnected"):
            coordinator.poll("connection")
        self.assertEqual(lookup_request(self.store, invalid["journal_id"]), saved)
        self.assertNotIn("record_ingestion", saved["progress"])
        self.assertEqual(coordinator.host.receipts, [])

    def test_closed_connection_recovers_saved_response_before_ingestion(self):
        coordinator = self.coordinator()
        original = coordinator.adapter_request("poll", {"connection_id": "connection", "after": None, "limit": 100},
                                                connection="connection")
        coordinator.dispatch(original["journal_id"])
        self.close_connection(coordinator)
        with patch.object(coordinator.transport, "submit", side_effect=AssertionError("No new provider request")):
            boundary = coordinator.poll("connection")
        recovered = lookup_request(self.store, original["journal_id"])
        self.assertEqual(boundary, recovered["progress"]["record_ingestion"]["ingestion_boundary"])
        self.assertEqual(coordinator.host.receipts[0]["receipt_id"], original["journal_id"])

    def test_closed_connection_keeps_unconfirmed_original_poll_pending(self):
        coordinator = self.coordinator()
        original = coordinator.adapter_request("poll", {"connection_id": "connection", "after": None, "limit": 100},
                                                connection="connection")
        self.close_connection(coordinator)
        with patch.object(coordinator, "dispatch", return_value=original) as dispatch:
            for _ in range(2):
                self.assertIsNone(coordinator.poll("connection"))
        self.assertEqual([item.args for item in dispatch.call_args_list], [(original["journal_id"],)] * 2)
        self.assertEqual(lookup_request(self.store, original["journal_id"]), original)
        self.assertEqual(coordinator.host.receipts, [])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_requests WHERE method='poll'").fetchone()[0], 1)

    def test_replayed_closed_poll_cannot_end_measurement_before_control_revocation(self):
        coordinator = self.coordinator()
        measurement = self.measurement(running=True)
        identity = measurement["measurement_id"]
        with patch("optpilot._evaluation_store.time.time", return_value=20):
            original = coordinator.poll("connection")
        request_measurement_close(self.store, identity, "cancelled", at=21, coordinator_id="coordinator")
        self.f.confirm(self.f.control(measurement, False, reported=measurement_fixture.boundary(0, 21, None)))
        self.close_connection(coordinator)
        self.assertEqual(coordinator.poll("connection"), original)
        with self.assertRaisesRegex(ValueError, "End boundary after control revocation"):
            coordinator.advance(identity)
        current = read_measurement(self.store, identity)
        self.assertEqual(current["status"], "closing")
        self.assertIsNone(current["end"])
        self.assertEqual(len(coordinator.transport.requests), 1)
        self.assertIsNone(read_evaluation(self.store, self.f.run)["sealed_at"])

    def test_cancelled_measurement_replays_closed_poll_without_settling_uncertain_stop(self):
        fixture = schedule_fixture.EvaluationSchedulesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.f.f
        store, identity = fixture.store, fixture.measurement
        event = fixture.record(7, 12)
        plan = fixture.plan({"kind": "record", "record_id": event}, slot="stop", at=13)
        saved = admit_scheduled_computation(store, plan, resolution={}, at=13, coordinator_id="coordinator")
        execution = prepare_execution(store, submission_id="original-stop", backend_binding={
            "adapter": f.fixture.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "scripted-stop", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}},
            input=None, prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "evaluation_run", "id": f.run}], at=13)
        update_execution(store, execution["execution_id"], state={
            "status": "submitted", "uncertainty": True, "backend_execution_id": "original-native",
            "native": {"reason": "Original start response was lost."}}, at=13.1)
        uncertain = read_execution(store, execution["execution_id"])
        computation = record_computation_attempt(store, saved["computation_id"], execution["execution_id"])
        request_measurement_close(store, identity, "cancelled", at=14, coordinator_id="coordinator")
        f.confirm(f.control(read_measurement(store, identity), False))
        host = HostDouble()
        host.session_metadata = lambda connection: {"sender_id": "interactive-sender"}
        transport = TransportDouble(store, f.fixture.environment, host)
        coordinator = InteractionCoordinator(store, f.run, environment_version=f.fixture.environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=None)
        # This schedule fixture has raw ledger polls, not authenticated private
        # receipts. Ack is a double here; the real callback host tests its recovery.
        coordinator.acknowledge_poll = Mock()
        boundary = coordinator.poll("interactive-connection")
        close = coordinator.adapter_request("close", {"connection_id": "interactive-connection", "action": "terminate"},
                                             connection="interactive-connection")
        reconcile_request(store, close["journal_id"], {"outcome": "ok", "value": {"disconnected": True, "terminated": True}})
        close_connection(store, close_journal_id=close["journal_id"], coordinator_id="coordinator")
        with patch("optpilot._interaction_coordinator.run_computation", return_value=computation) as run:
            for _ in range(2):
                current = coordinator.advance(identity)
                self.assertEqual(current["status"], "closing")
                self.assertEqual(current["closing_reason"], "cancelled")
                self.assertIsNone(current["end"])
        self.assertEqual([item.args[1] for item in run.call_args_list], [saved["computation_id"]] * 2)
        self.assertEqual(coordinator.poll("interactive-connection"), boundary)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(read_execution(store, execution["execution_id"]), uncertain)
        self.assertEqual(read_computation(store, saved["computation_id"]), computation)
        self.assertEqual(read_schedule_state(store, identity, slot="stop")["pending"]["computation_id"], saved["computation_id"])
        self.assertIsNone(read_evaluation(store, f.run)["sealed_at"])

    def test_required_initial_sources_fail_before_check_execution(self):
        self.source_variant("initial_check")
        coordinator = self.coordinator()
        self.streams(coordinator)
        computation = FunctionDouble(coordinator, True)
        coordinator.function = computation
        measurement = self.measurement()
        failed = coordinator.advance(measurement["measurement_id"])
        evidence = self.assert_failed_with_evidence(failed)
        self.assertEqual(evidence["sources"]["missing_error"], ["sensor"])
        self.assertEqual(evidence["sources"]["input"]["sources"]["sensor"], {"available": False})
        self.assertIsNone(failed["start"])
        self.assertEqual(computation.computations, [])

    def test_refresh_incomplete_call_acquires_late_result_with_new_inspect_only(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.apply(fixture.method(fixture.snapshot("accepted"), method="submit_call",
                                     request=fixture.call["adapter_journal_id"]))
        fixture.apply(fixture.method(fixture.snapshot("succeeded", result_status="incomplete")))
        coordinator = self.coordinator(fixture.fixture)
        coordinator.transport.inspect_snapshot = fixture.snapshot("succeeded", result_status="available", result=7)
        coordinator.refresh_calls("connection", poll_after=False)
        current = read_call(fixture.store, fixture.call_id)
        self.assertEqual(current["state"]["status"], "succeeded")
        self.assertEqual(current["state"]["result_status"], "available")
        self.assertEqual(current["state"]["result"], 7)
        self.assertEqual(current["adapter_journal_id"], fixture.call["adapter_journal_id"])
        self.assertEqual([item["method"] for item in coordinator.transport.requests], ["inspect_call"])

    def test_refresh_applies_saved_terminal_replies_and_skips_reconciled_history(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        submit = fixture.method(fixture.snapshot("accepted"), method="submit_call",
                                request=fixture.call["adapter_journal_id"])
        inspection = fixture.method(fixture.snapshot("succeeded", result_status="available", result=4))
        coordinator = self.coordinator(fixture.fixture)

        coordinator.refresh_calls("connection", poll_after=False)

        self.assertEqual(coordinator.transport.requests, [])
        self.assertEqual(read_call(fixture.store, fixture.call_id)["state"]["result"], 4)
        for journal_id in (submit, inspection):
            receipt = lookup_request(fixture.store, journal_id)["progress"]["call_reconciliation"]
            self.assertEqual([item["response_kind"] for item in receipt["observations"]], ["ok"])
        with patch("optpilot._batch_measurements.read_call", wraps=read_call) as read:
            coordinator.refresh_calls("connection", poll_after=False)
            read.assert_not_called()

    def test_refresh_reuses_pending_inspect_even_after_business_result_is_terminal(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        finished = fixture.snapshot("succeeded", result_status="available", result=4)
        fixture.apply(fixture.method(finished, method="submit_call", request=fixture.call["adapter_journal_id"]))
        coordinator = self.coordinator(fixture.fixture)
        inspection = coordinator.adapter_request("inspect_call", {"connection_id": "connection", "call_id": fixture.call_id},
                                                  connection="connection")
        coordinator.transport.inspect_snapshot = finished
        coordinator.refresh_calls("connection", poll_after=False)
        coordinator.refresh_calls("connection", poll_after=False)
        self.assertEqual([request["journal_id"] for request in coordinator.transport.requests], [inspection["journal_id"]])
        receipt = lookup_request(fixture.store, inspection["journal_id"])["progress"]["call_reconciliation"]
        self.assertEqual([item["response_kind"] for item in receipt["observations"]], ["ok"])

    def test_failed_call_still_queries_pending_native_diagnostics_without_resubmission(self):
        fixture = call_fixture.EvaluationCallUpdatesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.apply(fixture.method(fixture.snapshot("failed", result_status="unavailable"), method="submit_call",
                                     request=fixture.call["adapter_journal_id"]))
        execution = fixture.execution("failed-native", links=[{"kind": "call", "id": fixture.call_id}])
        link_call_executions(fixture.store, fixture.call_id, [execution["execution_id"]],
                             coordinator_id="coordinator", at=fixture.clock + 1)
        update_execution(fixture.store, execution["execution_id"],
            state={"status": "failed", "uncertainty": False, "native": None, "backend_execution_id": "failed-native"},
            result={"status": "pending", "usage": [], "issues": []}, at=fixture.clock + 2)
        coordinator = self.coordinator(fixture.fixture)
        coordinator.transport.inspect_snapshot = fixture.snapshot("failed", result_status="unavailable")
        coordinator.refresh_calls("connection", poll_after=False)
        self.assertEqual([item["method"] for item in coordinator.transport.requests], ["inspect_call"])
        update_execution(fixture.store, execution["execution_id"], result={"status": "incomplete", "usage": [], "issues": []})
        coordinator.refresh_calls("connection", poll_after=False)
        self.assertEqual([item["method"] for item in coordinator.transport.requests], ["inspect_call", "inspect_call"])
        update_execution(fixture.store, execution["execution_id"],
                         result={"status": "available", "value": {"stderr": "actual failure"}, "usage": [], "issues": []})
        coordinator.refresh_calls("connection", poll_after=False)
        self.assertEqual(len(coordinator.transport.requests), 2)
        current = read_call(fixture.store, fixture.call_id)
        self.assertEqual(current["state"]["status"], "failed")
        self.assertEqual(current["state"]["result_status"], "unavailable")
        self.assertEqual(current["adapter_journal_id"], fixture.call["adapter_journal_id"])

    def test_terminal_failed_poll_retains_evidence_but_does_not_block_a_fresh_read(self):
        coordinator = self.coordinator()
        failed = []
        for outcome in ("failed", "rejected", "unsupported"):
            request = coordinator.adapter_request("poll", {"connection_id": "connection", "after": None, "limit": 100},
                                                  connection="connection")
            result = {"outcome": outcome, "error": {"code": "read_failed", "message": "Original read ended.", "details": None}}
            reconcile_request(self.store, request["journal_id"], result)
            failed.append((request["journal_id"], result))
        cut = coordinator.poll("connection")
        self.assertEqual(cut["position"], 0)
        self.assertEqual(len(coordinator.transport.requests), 1)
        fresh = coordinator.transport.requests[0]
        self.assertNotIn(fresh["journal_id"], [identity for identity, _ in failed])
        self.assertIsNone(fresh["params"]["after"])
        for identity, original in failed:
            record = lookup_request(self.store, identity)
            self.assertEqual(record["terminal"], original)
            self.assertNotIn("record_ingestion", record["progress"])
        self.assertEqual(len(coordinator.host.receipts), 1)

    def test_required_context_sources_fail_with_saved_start_and_no_computation(self):
        self.source_variant("context")
        coordinator = self.coordinator()
        self.streams(coordinator)
        computation = FunctionDouble(coordinator, None)
        coordinator.function = computation
        measurement = self.measurement(running=True)
        failed = coordinator.advance(measurement["measurement_id"])
        evidence = self.assert_failed_with_evidence(failed)
        self.assertEqual(evidence["sources"]["missing_error"], ["sensor"])
        self.assertEqual(evidence["sources"]["input"]["context"]["measurement_start"], measurement["start"])
        self.assertIsNone(failed["context_computation_id"])
        self.assertEqual(computation.computations, [])

    def test_successful_context_output_outside_schema_fails_and_retains_computation(self):
        coordinator = self.coordinator()
        self.streams(coordinator)
        computation = FunctionDouble(coordinator, 0)  # Task declares a null context.
        coordinator.function = computation
        measurement = self.measurement(running=True)
        failed = coordinator.advance(measurement["measurement_id"])
        evidence = self.assert_failed_with_evidence(failed)
        self.assertTrue(evidence["issues"])
        saved = read_computation(self.store, evidence["computation_id"])
        self.assertEqual(saved["output"], 0)
        self.assertIsNone(saved["error"])
        self.assertIsNone(failed["context_computation_id"])
        self.assertEqual(saved["input"]["context"]["read_at"], measurement["start"])
        self.assertEqual(len(computation.computations), 1)

    def test_rejected_acquisition_enters_failed_close_instead_of_retrying_same_revision(self):
        coordinator = self.coordinator()
        measurement = self.f.admit()
        failed = coordinator.advance(measurement["measurement_id"])
        evidence = self.assert_failed_with_evidence(failed)
        self.assertEqual(lookup_request(self.store, evidence["adapter_journal_id"])["terminal"]["outcome"], "rejected")
        self.assertFalse(failed["assignments"][0]["active"])
        self.assertIsNone(failed["assignments"][0]["pending_journal_id"])
        finished = coordinator.advance(measurement["measurement_id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIsNone(finished["start"])
        self.assertIsNone(finished["end"])
        controls = [item for item in coordinator.transport.requests if item["method"] == "set_access"]
        self.assertEqual(len(controls), 1)
        self.assertEqual(controls[0]["params"]["expected_revision"], 0)
        self.assertEqual(finished["issues"], failed["issues"])

    def test_measure_handler_keeps_reply_pending_until_initialization_settles(self):
        coordinator = self.coordinator()
        coordinator.advance = lambda identity: read_measurement(self.store, identity)
        services = BatchProcedureServices(coordinator)
        journal_id = self.f.journal()
        params = lookup_request(self.store, journal_id)["params"]
        first = services.measure(self.store, journal_id, params)
        self.assertEqual(first["outcome"], "unconfirmed")
        self.assertIsNone(lookup_request(self.store, journal_id)["terminal"])
        reconcile_request(self.store, journal_id, first)
        self.assertEqual(services.measure(self.store, journal_id, params), first)
        with database(self.store) as db:
            rows = db.execute("SELECT measurement_id FROM evaluation_measurements WHERE evaluation_run_id=?", (self.f.run,)).fetchall()
        self.assertEqual(len(rows), 1)
        request_measurement_close(self.store, rows[0][0], "failed", coordinator_id="coordinator")
        completed = services.measure(self.store, journal_id, params)
        self.assertEqual(completed, {"outcome": "ok", "value": rows[0][0]})
        reconcile_request(self.store, journal_id, completed)
        self.assertEqual(lookup_request(self.store, journal_id)["terminal"], completed)

    def test_measurement_summary_reads_saved_boundaries_without_loading_history(self):
        measurement = self.f.admit()
        identity = measurement["measurement_id"]
        services = BatchProcedureServices(self.coordinator())
        summary = {"measurement_id": identity, "view": "summary"}

        def read(handlers, params):
            self.f.count += 1
            actor = read_evaluation(self.store, handlers.run_id)["procedure_run_id"]
            journal = accept_request(self.store, channel="service", scope_id=actor, actor_run_id=actor,
                request_id=f"get-measurement-{self.f.count}", method="get_measurement", params=params,
                evaluation_run_id=handlers.run_id)
            return handlers.get_measurement(self.store, journal["journal_id"], params)["value"]

        self.assertEqual(read(services, summary), {"measurement_id": identity, "status": "preparing"})
        self.f.confirm(self.f.control(measurement, True))
        running = self.f.start(measurement)
        self.assertEqual(read(services, summary), {"measurement_id": identity, "status": "running", "start": running["start"]})
        self.f.close(measurement)
        self.f.confirm(self.f.control(measurement, False))
        finished = self.f.finish(measurement)
        execution_id = self.runner(status="succeeded").procedure_execution_id
        uses = [{"execution_id": execution_id, "start": {**finished["start"], "wall_time": 10 + index},
                 "end": {**finished["end"], "wall_time": 11 + index}}
                for index in range(9_000)]
        self.assertGreater(len(encode(uses).encode()), 1024 * 1024)
        with database(self.store) as db, transaction(db):
            db.executemany("INSERT INTO evaluation_execution_uses VALUES (?,?,?,?)",
                           ((identity, index, execution_id, encode(use)) for index, use in enumerate(uses)))
        full = read(services, {"measurement_id": identity})
        self.assertEqual(full, {**{field: finished[field] for field in ("measurement_id", "task_instance",
            "participant", "purpose", "candidate", "candidate_run_id", "connection_id", "environment",
            "system_id", "status", "condition_records", "record_ids", "issues", "start", "end")},
            "execution_use": uses})

        @contextmanager
        def without_history(store):
            with database(store) as db:
                def authorize(action, table, column, _db, _source):
                    if action == sqlite3.SQLITE_READ and (table == "evaluation_execution_uses" or
                            (table == "evaluation_measurements" and column == "execution_use_json")):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                db.set_authorizer(authorize)
                yield db

        with patch("optpilot._evaluation_measurements.database", without_history):
            self.assertEqual(read(services, summary), {"measurement_id": identity, "status": "completed",
                "start": finished["start"], "end": finished["end"]})
            for run, environment in ((self.f.fixture.run, self.f.fixture.environment),
                    (self.f.run, self.f.fixture.save_environment("another-environment", mode="create"))):
                mismatched = BatchProcedureServices(SimpleNamespace(store=self.store, run_id=run, environment_version=environment))
                with self.assertRaisesRegex(ValueError, "outside this batch Evaluation"):
                    read(mismatched, summary)

    def runner(self, *, status, uncertainty=False):
        execution = prepare_execution(self.store, submission_id="procedure-original",
            backend_binding={"adapter": self.f.fixture.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "scripted-backend", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}},
            input=None, prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "evaluation_run", "id": self.f.run}, {"kind": "program_run", "id": self.f.procedure}], at=3)
        # Exercise step/observation/cleanup with an already-admitted provider;
        # constructor startup and real processes have separate integration tests.
        runner = BatchEvaluationRunner.__new__(BatchEvaluationRunner)
        runner.store, runner.run_id = self.store, self.f.run
        runner.procedure_id, runner.procedure_execution_id = self.f.procedure, execution["execution_id"]
        runner.procedure_submission = "procedure-original"
        runner.procedure_backend = ProcedureBackendDouble(status=status, uncertainty=uncertainty)
        runner.function_backend = None
        runner.coordinator = self.coordinator()
        runner.coordinator.refresh_calls = Mock()
        runner.handlers = SimpleNamespace(tick=Mock())
        runner.gateway = SimpleNamespace(pump=Mock())
        runner._reports = Mock()
        return runner

    def test_confirmed_procedure_terminal_requests_executor_cleanup_and_rejects_local_call(self):
        measurement = self.measurement(running=True)
        bind_context_computation(self.store, measurement["measurement_id"], self.f.computation(measurement),
                                 coordinator_id="coordinator", at=11)
        call = admit_value_submission(self.store, measurement["assignments"][0]["actor_run_id"],
            {"type": "submit_value", "submission_id": "never-dispatched", "measurement_id": measurement["measurement_id"],
             "decision": "choose", "operation": "work", "value": 2}, coordinator_id="coordinator", at=12)
        runner = self.runner(status="succeeded")
        result = runner.step()
        self.assertEqual(read_actor(self.store, self.f.procedure)["state"]["status"], "succeeded")
        self.assertIsNotNone(read_actor(self.store, self.f.procedure)["activity_ended_at"])
        closing = read_measurement(self.store, measurement["measurement_id"])
        self.assertEqual((closing["status"], closing["closing_reason"]), ("closing", "failed"))
        candidate = read_candidate_run(self.store, self.f.candidate_run)
        self.assertIsNotNone(candidate["close_requested_at"])
        self.assertIsNone(candidate["closed_at"])
        rejected = read_call(self.store, call["call_id"])
        self.assertEqual(rejected["state"]["status"], "rejected")
        self.assertIsNone(rejected["adapter_journal_id"])
        self.assertEqual(rejected["execution_ids"], [])
        with database(self.store) as db:
            self.assertEqual(db.execute("""SELECT COUNT(*) FROM evaluation_requests WHERE evaluation_run_id=?
                AND channel='service' AND method IN ('close_candidate','end_measurement','close_system')""", (self.f.run,)).fetchone()[0], 0)
            closes = db.execute("""SELECT request_id,actor_run_id,scope_id FROM evaluation_requests
                WHERE evaluation_run_id=? AND channel='adapter' AND method='close'""", (self.f.run,)).fetchall()
        self.assertEqual([tuple(row) for row in closes], [("batch:cleanup:" + self.f.run + ":connection", None, "")])
        runner.gateway.pump.assert_called_once_with(runner.procedure_backend, runner.procedure_submission)
        self.assertIsNone(result["run"]["sealed_at"])
        self.assertTrue(result["blockers"])

    def test_uncertain_procedure_observation_does_not_trigger_terminal_cleanup(self):
        measurement = self.f.admit()
        runner = self.runner(status="failed", uncertainty=True)
        runner.step()
        self.assertTrue(read_actor(self.store, self.f.procedure)["state"]["uncertainty"])
        self.assertIsNone(read_actor(self.store, self.f.procedure)["activity_ended_at"])
        self.assertEqual(read_measurement(self.store, measurement["measurement_id"])["status"], "preparing")
        self.assertIsNone(read_candidate_run(self.store, self.f.candidate_run)["close_requested_at"])
        self.assertEqual(runner.coordinator.transport.requests, [])

    def test_active_step_defers_full_audit_after_pumping_channels_reports_and_budgets(self):
        runner = self.runner(status="running")
        order = []
        runner.gateway.pump.side_effect = lambda *args: order.append("gateway")
        runner.handlers.tick.side_effect = lambda: order.append("tick")
        runner._reports.side_effect = lambda: order.append("reports")
        runner._batch_broker = SimpleNamespace(reconcile_budget=lambda run: order.append("budget"))
        runner._tool_broker = SimpleNamespace(tick=lambda: order.append("tools"))
        from optpilot._evaluation_lifecycle import _runner_close_blockers

        def gate(*args):
            order.append("gate")
            return _runner_close_blockers(*args)

        with patch("optpilot._batch_runner._runner_close_blockers", side_effect=gate), \
             patch("optpilot._evaluation_lifecycle._blockers", side_effect=AssertionError("full audit")), \
             patch("optpilot._batch_runner.record_evaluation_activity_end", side_effect=AssertionError("activity end")), \
             patch("optpilot._batch_runner.seal_evaluation", side_effect=AssertionError("seal")):
            result = runner.step()
        self.assertEqual(order, ["gateway", "tick", "reports", "budget", "tools", "gate"])
        self.assertEqual(len(result["blockers"]), 1)
        self.assertTrue(result["blockers"][0]["path"].startswith("actors/"))
        self.assertIsNone(result["run"]["activity_ended_at"])
        self.assertIsNone(result["run"]["sealed_at"])


if __name__ == "__main__":
    unittest.main()
