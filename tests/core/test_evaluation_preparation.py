"""Fixed Background.prepare authority, ordering and recovery."""

from concurrent.futures import Future
from copy import deepcopy
from functools import partial
from time import time
import unittest
from unittest.mock import patch

import test_evaluation_measurements as fixtures
from test_batch_orchestration import FunctionDouble, HostDouble, TransportDouble
from optpilot._content_identity import request_digest
from optpilot._evaluation_call_updates import reconcile_call_request
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_measurements import (
    confirm_control_change, finish_measurement, read_measurement, request_measurement_close, stage_control_change,
)
from optpilot._evaluation_preparation import (
    admit_preparation_call, check_preparation_permission, finish_preparation_source,
    preparation_permission_input, prepare_preparation_intent,
)
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._experiment_store import database, encode, transaction
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot.evaluation_ledger import read_actor


class PreparationTransport(TransportDouble):
    def __init__(self, *args):
        super().__init__(*args)
        self.submissions = []
        self.preparation_outcome = "ok"
        self.control_outcome = "ok"
        self.wait = False
        self.fail_once = False

    def submit(self, journal_id, *, timeout):
        journal = lookup_request(self.store, journal_id)
        params = journal["params"]
        method = journal["method"]
        self.requests.append(journal)
        if method == "poll":
            messages = self.poll_messages.pop(0) if self.poll_messages else []
            connection_id = journal["connection_id"]
            offset = self.offsets.get(connection_id, 0) + len(messages)
            self.offsets[connection_id] = offset
            result = {"outcome": "ok", "value": {"messages": messages, "gap": False,
                "boundary": fixtures.boundary(0, time(), None),
                "cursor": f"callback:{self.binding['provider_id']}:{connection_id}:{offset}"}}
        elif method == "submit_call":
            call_id = params["message"]["payload"]["call_id"]
            self.submissions.append(journal_id)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("coordinator stopped after saving intent")
            if self.preparation_outcome != "ok":
                result = {"outcome": self.preparation_outcome,
                          "error": {"code": "fixture", "message": "No snapshot.", "details": None}}
            else:
                result = {"outcome": "ok", "value": self.snapshot(call_id)}
        elif method == "inspect_call":
            result = {"outcome": "ok", "value": self.snapshot(params["call_id"])}
        elif method == "set_access" and params["active"] and self.control_outcome != "ok":
            result = {"outcome": self.control_outcome,
                      "error": {"code": "fixture", "message": "No acquired control.", "details": None}}
        elif method == "set_access":
            with database(self.store) as db:
                position = db.execute("""SELECT s.last_position FROM evaluation_systems s
                    JOIN evaluation_connections c USING(system_id) WHERE c.connection_id=?""",
                    (journal["connection_id"],)).fetchone()[0]
            result = {"outcome": "ok", "value": {"assignment_id": params["assignment_id"],
                "revision": 1 + params["expected_revision"], "active": params["active"],
                "boundary": fixtures.boundary(position, time(), None)}}
        else:
            raise AssertionError(f"Unexpected Adapter method: {method}")
        reconcile_request(self.store, journal_id, result)
        if method == "poll":
            # Stand in for the transport's reserved, committed receipt.
            receipt = {"binding": self.binding, "received": {"result_digest": request_digest(result)}}
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                           (encode({**journal["progress"], "adapter_transport": receipt}), journal_id))
        future = Future()
        future.set_result(lookup_request(self.store, journal_id))
        return future

    def snapshot(self, call_id):
        return {"call_id": call_id, "status": "running" if self.wait else "succeeded", "uncertainty": False,
                "uncertain_about": [], "result_status": "pending" if self.wait else "available",
                **({} if self.wait else {"result": 5})}


class EvaluationPreparationTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationMeasurementTests()
        save = self.f.save

        def add_preparations(doc, name):
            if name == "instance":
                doc["spec"]["background"]["prepare"] = [
                    {"operation": "work", "arguments": 11},
                    {"operation": "work", "arguments": 22},
                ]
            if name == "measurement-evaluation":
                fixture = self.f.fixture
                fixture.environment = fixture.save_environment("created-preparation-environment", mode="create")
                fixture.open = partial(fixture.open, mode="create")
                doc["spec"]["environments"]["lab"] = fixture.environment
            return save(doc, name)

        with patch.object(self.f, "save", side_effect=add_preparations):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.measurement = self.f.admit()
        self.identity = self.measurement["measurement_id"]
        self.coordinator_id = "coordinator"
        self.sender = "core:" + self.f.run + ":connection"
        self.f.fixture.stream(self.sender)
        self.f.fixture.stream("adapter")

    def call(self, index, at=None):
        return admit_preparation_call(self.store, self.identity, index, coordinator_id=self.coordinator_id, at=at)

    def permission(self, call, *, output=True, value=None, finish=True, error=False):
        result = admit_computation(self.store, self.f.run, purpose="call_prepare_permissions",
            owner_version=self.f.evaluation, function_pointer="/spec/permissions",
            cause_key=f"call:{call['call_id']}:prepare_permissions",
            input=preparation_permission_input(call) if value is None else value, resolution={})
        if finish:
            result = finish_computation(self.store, result["computation_id"],
                **({"error": "failed permissions"} if error else {"output": output}))
        return result["computation_id"]

    def control(self, source, active):
        current = read_measurement(self.store, self.identity)
        assignment = next(item for item in current["assignments"] if item["source_key"] == source)
        params = {"connection_id": current["connection_id"], "assignment_id": assignment["assignment_id"],
                  "expected_revision": assignment["revision"], "active": active, "control": assignment["control"]}
        journal = accept_request(self.store, channel="adapter", scope_id="",
            request_id=f"control:{source}:{assignment['revision']}", method="set_access", params=params,
            evaluation_run_id=self.f.run, environment_version=self.f.fixture.environment,
            connection_id=current["connection_id"])["journal_id"]
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=journal,
                             coordinator_id=self.coordinator_id)
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {"assignment_id": assignment["assignment_id"],
            "revision": assignment["revision"] + 1, "active": active, "boundary": fixtures.boundary(0, time(), None)}})
        return confirm_control_change(self.store, adapter_journal_id=journal, coordinator_id=self.coordinator_id)

    def submit(self, call, permission):
        return prepare_preparation_intent(self.store, call["call_id"], permission, coordinator_id=self.coordinator_id,
                                          sender_id=self.sender)

    def confirm_success(self, call):
        journal = call["adapter_journal_id"]
        snapshot = {"call_id": call["call_id"], "status": "succeeded", "uncertainty": False, "uncertain_about": [],
                    "result_status": "available", "result": 5}
        reconcile_request(self.store, journal, {"outcome": "ok", "value": snapshot})
        return reconcile_call_request(self.store, call["call_id"], adapter_journal_id=journal, coordinator_id=self.coordinator_id)

    def finish_source(self, call):
        finish_preparation_source(self.store, call["call_id"], coordinator_id=self.coordinator_id)

    def coordinator(self, transport=None):
        host = HostDouble()
        environment = self.f.fixture.environment
        transport = transport or PreparationTransport(self.store, environment, host)
        coordinator = InteractionCoordinator(self.store, self.f.run, environment_version=environment,
            coordinator_id=self.coordinator_id, host=host, transport=transport, function_backend=None, candidates=None)
        permissions = FunctionDouble(coordinator, True)
        context = FunctionDouble(coordinator, None)
        coordinator.function = lambda **kwargs: (context if kwargs["purpose"] == "context" else permissions)(**kwargs)
        return coordinator

    def test_exact_permission_identity_and_release_before_each_subsequent_step(self):
        first = self.call(0)
        self.assertEqual(self.call(0, at=1), first)
        self.assertEqual(preparation_permission_input(first), {
            "principal": {"role": "background", "run_id": first["actor_run_id"], "participant": "participant",
                          "measurement_id": self.identity, "prepare_index": 0},
            "service": "prepare_call", "arguments": {"operation": "work", "arguments": 11},
        })
        with self.assertRaisesRegex(ValueError, "original permissions"):
            self.control("prepare:0", True)
        with self.assertRaisesRegex(ValueError, "Prior preparation"):
            self.control("candidate:fixed", True)
        with self.assertRaisesRegex(ValueError, "Prior preparation"):
            self.call(1)
        for index in range(2):
            call = self.call(index)
            permission = self.permission(call)
            with self.assertRaisesRegex(ValueError, "confirmed control"):
                self.submit(call, permission)
            self.control(f"prepare:{index}", True)
            submitted = self.submit(call, permission)
            self.assertEqual(self.submit(call, permission), submitted)
            journal = lookup_request(self.store, submitted["adapter_journal_id"])
            self.assertEqual(journal["params"]["message"]["payload"]["arguments"], (index + 1) * 11)
            self.confirm_success(submitted)
            with self.assertRaisesRegex(ValueError, "release control"):
                self.finish_source(submitted)
            self.control(f"prepare:{index}", False)
            self.finish_source(submitted)
            self.finish_source(submitted)
            self.assertIsNotNone(read_actor(self.store, call["actor_run_id"])["activity_ended_at"])
        self.control("candidate:fixed", True)
        timestamp = time()
        started = self.f.start(self.measurement, at=timestamp, boundary=fixtures.boundary(0, timestamp, None))
        self.assertEqual(started["status"], "running")
        stamp = time()
        request_measurement_close(self.store, self.identity, "procedure", coordinator_id=self.coordinator_id, at=stamp)
        self.control("candidate:fixed", False)
        stamp = time()
        self.assertEqual(finish_measurement(self.store, self.identity, coordinator_id=self.coordinator_id,
            boundary=fixtures.boundary(0, stamp, None), at=stamp)["status"], "completed")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'").fetchone()[0], 2)

    def test_forged_permission_and_denial_cannot_grant_control_or_send(self):
        call = self.call(0)
        forged = deepcopy(preparation_permission_input(call))
        forged["arguments"]["arguments"] = 22
        with self.assertRaisesRegex(ValueError, "fixed|frozen source"):
            self.permission(call, value=forged)
        permission = self.permission(call, error=True)
        rejected = check_preparation_permission(self.store, call["call_id"], permission, coordinator_id=self.coordinator_id)
        self.assertEqual(rejected["state"]["status"], "rejected")
        self.assertEqual(rejected["state"]["error"]["code"], "forbidden")
        with self.assertRaisesRegex(ValueError, "original permissions"):
            self.control("prepare:0", True)
        self.assertIsNone(self.call(0)["adapter_journal_id"])

    def test_closing_waits_for_pending_permission_then_rejects_unsent_call(self):
        call = self.call(0)
        permission = self.permission(call, finish=False)
        request_measurement_close(self.store, self.identity, "failed", coordinator_id=self.coordinator_id)
        with self.assertRaisesRegex(ValueError, "permission is unresolved"):
            finish_measurement(self.store, self.identity, coordinator_id=self.coordinator_id)
        finish_computation(self.store, permission, output=True)
        failed = finish_measurement(self.store, self.identity, coordinator_id=self.coordinator_id)
        self.assertEqual((failed["status"], failed["start"], failed["end"]), ("failed", None, None))
        self.assertEqual(self.call(0)["state"]["status"], "rejected")
        self.assertIsNone(self.call(0)["adapter_journal_id"])

    def test_coordinator_recovers_original_intent_then_waits_for_execution(self):
        coordinator = self.coordinator()
        coordinator.transport.fail_once = True
        coordinator.transport.wait = True
        with self.assertRaisesRegex(RuntimeError, "after saving intent"):
            coordinator.advance(self.identity)
        first = self.call(0)
        journal = first["adapter_journal_id"]
        self.assertIsNotNone(journal)
        coordinator = self.coordinator(coordinator.transport)
        self.assertEqual(coordinator.advance(self.identity)["status"], "preparing")
        self.assertEqual(coordinator.transport.submissions, [journal, journal])
        with self.assertRaisesRegex(ValueError, "Prior preparation"):
            self.call(1)
        coordinator.transport.wait = False
        result = coordinator.advance(self.identity)
        self.assertEqual(result["status"], "running")
        second = self.call(1)
        self.assertEqual(coordinator.transport.submissions[:3], [journal, journal, second["adapter_journal_id"]])
        self.assertEqual(len(coordinator.transport.submissions), 4)  # Two preparations plus one candidate call and one retry.

    def test_terminal_adapter_failure_without_snapshot_leaves_no_interval(self):
        coordinator = self.coordinator()
        coordinator.transport.preparation_outcome = "failed"
        self.assertEqual(coordinator.advance(self.identity)["status"], "closing")
        first = self.call(0)
        self.assertEqual(first["state"]["status"], "submitted")
        saved = lookup_request(self.store, first["adapter_journal_id"])
        self.assertEqual(saved["terminal"]["outcome"], "failed")
        failed = coordinator.advance(self.identity)
        self.assertEqual((failed["status"], failed["start"], failed["end"]), ("failed", None, None))
        self.assertEqual(read_call(self.store, first["call_id"]), first)
        self.assertEqual(coordinator.transport.submissions, [saved["journal_id"]])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 1)

    def test_control_rejection_prevents_any_adapter_call(self):
        coordinator = self.coordinator()
        coordinator.transport.control_outcome = "rejected"
        self.assertEqual(coordinator.advance(self.identity)["status"], "closing")
        self.assertIsNone(self.call(0)["adapter_journal_id"])
        self.assertEqual(coordinator.advance(self.identity)["status"], "failed")
        self.assertEqual(coordinator.transport.submissions, [])

    def test_unconfirmed_submission_keeps_original_method_and_stops_preparation(self):
        coordinator = self.coordinator()
        coordinator.transport.preparation_outcome = "unconfirmed"
        self.assertEqual(coordinator.advance(self.identity)["status"], "closing")
        first = self.call(0)
        journal = lookup_request(self.store, first["adapter_journal_id"])
        self.assertIsNone(journal["terminal"])
        self.assertEqual(journal["unconfirmed"]["outcome"], "unconfirmed")
        self.assertEqual(coordinator.advance(self.identity)["status"], "failed")
        self.assertEqual(self.call(0), first)
        self.assertEqual(coordinator.transport.submissions, [journal["journal_id"]])
