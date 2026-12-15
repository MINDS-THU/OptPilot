"""Batch broker provenance/recovery with an explicitly simulated Backend."""

from contextlib import ExitStack
from copy import deepcopy
import os
import time
import unittest
from unittest.mock import Mock, patch

import test_docker_execution_deadline as deadline_fixture
import test_evaluation_calls as calls_fixture
from test_function_runtime import raw_output
from optpilot._batch_execution import BatchExecutionBroker, GuardedCleanupBroker, native_batch_input
from optpilot._content_identity import request_digest
from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_store import read_json
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database, encode, transaction
from optpilot._native_docker_engine import DockerEngineStopUnconfirmed
from optpilot.definition_resources import freeze_file
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.docker_execution_backend import DockerExecutionBackend


class BatchBackendDouble:
    """Simulate response loss without presenting it as a real sandbox test."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.config = {"double": True}
        self.output, self.status, self.result_status = raw_output("0"), "succeeded", "available"
        self.uncertainty, self.ready, self.response_loss, self.cancel_loss = False, True, False, False
        self.requests, self.submissions, self.cancellations = {}, [], []
        self.preparations = 0
        self.metered, self.reject_limited = False, False
        self.applied, self.final_usage = [], None
        self.reject_before_native, self.result_loss = False, False
        self.submission_results = []

    def binding(self, store):
        return {"adapter": self.fixture.fixture.fixture.program, "config": self.config, "credentials": {}}

    def describe(self):
        return {"backend_id": "batch-double", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {},
                "meters": {"steps": {"unit": "steps", "enforcement": ["admission", "hard"]}} if self.metered else {}}

    def prepare(self, input, limits):
        self.preparations += 1
        ready = self.ready and not (limits and self.reject_limited)
        value = {"ready": ready, "issues": [] if ready else ["not ready"], "versions": [],
                 "estimates": {"steps": 1} if self.metered else {}}
        if ready:
            value["request"] = {"input": deepcopy(input)}
            if self.metered:
                value["request"]["limits"] = deepcopy(limits)
        self.applied.append(deepcopy(limits))
        return value

    def submit(self, submission_id, request):
        with database(self.fixture.store) as db:
            execution = db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id=?", (submission_id,)).fetchone()
            call = db.execute("SELECT execution_ids_json FROM evaluation_calls WHERE call_id=?", (self.fixture.current_call["call_id"],)).fetchone()
            assert execution is not None and execution[0] in call[0], "Core intent and links must precede effects"
            if self.metered:
                hold = db.execute("SELECT execution_id FROM evaluation_budget_reservations WHERE submission_id=?",
                                  (submission_id,)).fetchone()
                assert hold is not None and hold[0] == execution[0], "Budget staging must precede native dispatch"
        if submission_id in self.requests:
            assert self.requests[submission_id] == request
        else:
            self.requests[submission_id] = deepcopy(request)
        self.submissions.append(submission_id)
        if self.response_loss:
            self.response_loss = False
            raise OSError("simulated lost submit response")
        return self.inspect(submission_id)

    def inspect(self, submission_id, backend_execution_id=None):
        if submission_id not in self.requests:
            raise ValueError("Unknown submission")
        if self.reject_before_native:
            assert backend_execution_id is None
            return {"status": "rejected", "uncertainty": False, "native": {"admission": "expired"}}
        return {"status": self.status, "uncertainty": self.uncertainty, "native": None,
                "backend_execution_id": "native-one"}

    def submission_result(self, submission_id):
        assert self.reject_before_native and submission_id in self.requests
        self.submission_results.append(submission_id)
        if self.result_loss:
            self.result_loss = False
            raise OSError("simulated lost submission result")
        return {"status": "unavailable", "usage": [], "issues": ["Durable rejection before native creation."]}

    def results(self, identity):
        result = {"status": self.result_status, "usage": [], "issues": []}
        if self.result_status == "available":
            result["value"] = self.output
        return result

    def cancel(self, identity):
        self.cancellations.append(identity)
        if self.cancel_loss:
            raise OSError("simulated cancellation acknowledgement loss")
        return {"accepted": True, "reason": "requested"}

    def budget_usage(self, submission_id, backend_execution_id):
        assert submission_id in self.requests and backend_execution_id == (None if self.reject_before_native else "native-one")
        return self.final_usage


@unittest.skipUnless(os.name == "posix", "Private durable broker cancellation requires POSIX locks")
class BatchExecutionTests(unittest.TestCase):
    budget = None
    backend_type = BatchBackendDouble
    environment_mode = "connect"

    def setUp(self):
        f = self.fixture = calls_fixture.EvaluationCallsTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store = f.store
        self.backend = self.backend_type(f)
        self.backend.metered = self.budget is not None
        self.config = {"backend": "simulation", "worker_command": ["python", "simulate.py"], "resource_pointers": []}
        records = f.fixture.fixture

        def environment(name, *, interface=None, **kwargs):
            return register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": "Environment", "spec": {
                "environment_interface": interface or records.interface, "implementation": records.program,
                "mode": self.environment_mode, "config": self.config, "backends": {"simulation": self.backend.binding(self.store)},
            }}, artifact_id=name)["ref"]

        records.save_environment = environment
        original_open = records.open

        def open_configured(*args, **kwargs):
            if self.environment_mode == "create":
                kwargs["system"] = "private"
            return original_open(*args, **kwargs, mode=self.environment_mode, config=self.config,
                                 description={**records.description, "configuration_schema": True})

        records.open = open_configured
        f.configure(budget=self.budget)
        self.call, _ = f.ready_call()
        f.current_call = self.call
        self.env = records.environment
        self.deployment = {"test": "explicit transport fixture"}
        self.binding = {"provider_id": "provider", "deployment": self.deployment}
        journal = lookup_request(self.store, self.call["adapter_journal_id"])
        # This unit fixture models the already validated transport binding.
        # Integration tests exercise AdapterRuntime's real wire path separately.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode({**journal["progress"], "adapter_transport": {"binding": self.binding}}), journal["journal_id"]))
        self.intent = {"provider_id": "provider", "system_id": self.call["system_id"], "call_id": self.call["call_id"],
                       "initial": None, "config": self.config, **journal["params"],
                       "submission_id": "batch:provider:" + self.call["call_id"]}
        self.broker = self.make_broker()

    def make_broker(self):
        return BatchExecutionBroker(self.store, environment_version=self.env, provider_id="provider",
                                    deployment=self.deployment, coordinator_id="coordinator", backend=self.backend)

    def test_null_and_zero_are_results_and_exact_retry_does_not_resubmit(self):
        self.assertEqual(self.broker.submit(self.intent)["result"], 0)
        self.assertEqual(self.make_broker().submit(self.intent)["result"], 0)
        self.assertEqual(len(self.backend.submissions), 1)
        self.assertEqual(len(read_call(self.store, self.call["call_id"])["execution_ids"]), 1)

    def test_successful_json_null_is_available(self):
        self.backend.output = raw_output("null")
        result = self.broker.submit(self.intent)
        self.assertEqual(result["result_status"], "available")
        self.assertIsNone(result["result"])

    def test_changed_input_or_provider_is_rejected_before_backend(self):
        for field, value in (("initial", 4), ("provider_id", "other"), ("revision", 99), ("submission_id", "another")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "original checked call"):
                self.broker.submit({**self.intent, field: value})
        self.assertEqual(self.backend.preparations, 0)
        self.assertEqual(self.backend.submissions, [])

    def test_inspect_does_not_start_unsubmitted_intent(self):
        with self.assertRaisesRegex(ValueError, "cannot launch"):
            self.broker.inspect(self.intent)
        self.assertEqual(self.backend.preparations, 0)

    def test_recovery_after_submit_response_loss_reuses_original_preparation(self):
        self.backend.response_loss = True
        with self.assertRaises(OSError):
            self.broker.submit(self.intent)
        self.backend.ready = False
        result = self.make_broker().submit(self.intent)
        self.assertEqual(result["result"], 0)
        self.assertEqual(self.backend.preparations, 1)
        self.assertEqual(len(self.backend.requests), 1)

    def test_preparation_failure_can_be_retried_without_erasing_attempt(self):
        self.backend.ready = False
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.broker.submit(self.intent)
        self.backend.ready = True
        self.assertEqual(self.broker.submit(self.intent)["result"], 0)
        progress = lookup_request(self.store, self.call["adapter_journal_id"])["progress"]
        self.assertEqual(len(progress["execution_preparations"]), 2)

    def test_terminal_execution_with_pending_result_is_not_reprepared(self):
        self.backend.result_status = "pending"
        self.assertEqual(self.broker.submit(self.intent)["result_status"], "pending")
        self.backend.ready = False
        self.backend.result_status = "available"
        self.assertEqual(self.make_broker().inspect(self.intent)["result"], 0)
        self.assertEqual(self.backend.preparations, 1)
        self.assertEqual(len(self.backend.submissions), 1)

    def test_fresh_inspect_acquires_late_complete_result_from_original_native_execution(self):
        self.backend.result_status = "incomplete"
        self.assertEqual(self.broker.submit(self.intent)["result_status"], "incomplete")
        execution_id = read_call(self.store, self.call["call_id"])["execution_ids"][0]
        original = read_execution(self.store, execution_id)
        self.backend.ready = False
        self.backend.result_status = "available"
        self.assertEqual(self.make_broker().inspect(self.intent)["result"], 0)
        recovered = read_execution(self.store, execution_id)
        self.assertEqual(recovered["backend_execution_id"], original["backend_execution_id"])
        self.assertEqual(recovered["result"]["status"], "available")
        self.assertEqual(self.backend.preparations, 1)
        self.assertEqual(len(self.backend.submissions), 1)

    def test_submit_retry_with_completed_execution_only_queries_missing_result(self):
        self.backend.result_status = "incomplete"
        self.assertEqual(self.broker.submit(self.intent)["result_status"], "incomplete")
        execution_id = read_call(self.store, self.call["call_id"])["execution_ids"][0]
        self.backend.ready = False
        self.assertEqual(self.make_broker().submit(self.intent)["result_status"], "incomplete")
        self.backend.result_status = "available"
        self.assertEqual(self.make_broker().submit(self.intent)["result"], 0)
        self.assertEqual(read_execution(self.store, execution_id)["backend_execution_id"], "native-one")
        self.assertEqual(read_call(self.store, self.call["call_id"])["execution_ids"], [execution_id])
        self.assertEqual(self.backend.preparations, 1)
        self.assertEqual(len(self.backend.submissions), 1)

    def test_malformed_output_is_incomplete_without_another_execution(self):
        self.backend.output = raw_output('log line\n{"result": 7}')
        result = self.broker.submit(self.intent)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["result_status"], "incomplete")
        self.assertNotIn("result", result)
        self.assertEqual(self.make_broker().submit(self.intent), result)
        self.assertEqual(len(self.backend.requests), 1)

    def test_cancellation_is_journaled_and_replay_does_not_cancel_twice(self):
        self.backend.status, self.backend.result_status = "running", "pending"
        self.broker.submit(self.intent)
        result = self.broker.cancel(self.intent, "cancel-1")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["snapshot"]["status"], "running")
        self.assertEqual(self.make_broker().cancel(self.intent, "cancel-1"), result)
        self.assertEqual(self.backend.cancellations, ["native-one"])

    def test_lost_cancel_response_is_not_redispatched(self):
        self.backend.status, self.backend.result_status = "running", "pending"
        self.broker.submit(self.intent)
        self.backend.cancel_loss = True
        with self.assertRaises(OSError):
            self.broker.cancel(self.intent, "cancel-1")
        with self.assertRaisesRegex(RuntimeError, "not repeated"):
            self.make_broker().cancel(self.intent, "cancel-1")
        self.assertEqual(self.backend.cancellations, ["native-one"])

    def test_resource_lookalikes_are_data_and_only_explicit_pointer_grants(self):
        path = self.fixture.fixture.fixture.root / "input.txt"
        path.write_text("fixed")
        resource = freeze_file(self.store, path)
        environment = {"config": self.config, "implementation": self.fixture.fixture.fixture.program}
        original = native_batch_input(self.store, environment, initial=None, arguments={"file": resource})
        self.assertEqual(original["resources"], [])
        explicit = {**environment, "config": {**self.config, "resource_pointers": ["/arguments/file"]}}
        self.assertEqual(native_batch_input(self.store, explicit, initial=None, arguments={"file": resource})["resources"], [resource])
        with self.assertRaisesRegex(ValueError, "selector does not exist"):
            native_batch_input(self.store, explicit, initial=None, arguments={})

    def test_native_intent_retains_original_argument_data(self):
        self.broker.submit(self.intent)
        with database(self.store) as db:
            row = db.execute("SELECT input_blob FROM evaluation_executions").fetchone()
            value = read_json(db, row[0])
        self.assertEqual(value["stdin"], {"initial": None, "arguments": 2})
        self.assertEqual(value["command"], ["python", "simulate.py"])


@unittest.skipUnless(os.name == "posix", "Guarded cleanup uses POSIX submission locks")
class GuardedCleanupTests(unittest.TestCase):
    """Real call, execution and provider ledgers. No Docker commands or Docker daemon."""

    def setUp(self):
        fixture = self.fixture = BatchExecutionTests()
        fixture.environment_mode = "create"
        fixture.backend_type = lambda f: DockerExecutionBackend(f.store.parent / "simulation",
            resource_store=f.store, image_id=deadline_fixture.IMAGE, hard_wall_time=True, native_engine_reads=True)
        fixture.budget = {"limits": [{"meter": "wall_time_seconds", "limit": int(time.time()) + 120, "enforcement": "hard"}]}
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store, self.backend, self.intent = fixture.store, fixture.backend, fixture.intent
        self.run_id, self.identity = fixture.call["evaluation_run_id"], "c" * 64
        self.submission = self.intent["submission_id"]
        self.cancel_id = "terminate:" + self.intent["system_id"] + ":" + self.intent["call_id"]
        self.deployment = {"format": "optpilot.batch-adapter-guarded.v1", "environment_version": fixture.env,
            "configuration": {"run_id": self.run_id, "environment_version": fixture.env}}
        self.options = dict(run_id=self.run_id, environment_version=fixture.env, provider_id="provider",
            deployment=self.deployment, coordinator_id="coordinator", backend=self.backend, budget_description=None)
        # Complete the synthetic transport receipts for this guarded deployment.
        journal = lookup_request(self.store, fixture.call["adapter_journal_id"])
        binding = {"provider_id": "provider", "deployment": self.deployment}
        journal["progress"]["adapter_transport"]["binding"] = binding
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET resolution_json=? WHERE id=?", (encode({"batch": {
                "host": self.deployment, "coordinator_id": "coordinator"}}), self.run_id))
            db.execute("UPDATE evaluation_connections SET resolution_json=? WHERE connection_id=?",
                       (encode(binding), self.intent["connection_id"]))
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode(journal["progress"]), journal["journal_id"]))
        fixture.broker.binding = binding
        self.backend.journal.endpoint({"daemon_id": "synthetic"})
        self.reader = self.backend._engine_reader = Mock(spec=["_stop_verified"])
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.backend, "_connect"))
        stack.enter_context(patch.object(self.backend, "_inspect", side_effect=lambda *_: deepcopy(self.native)))
        stack.enter_context(patch.object(self.backend, "_command", side_effect=AssertionError("No CLI")))
        stack.enter_context(patch.object(self.backend, "results", side_effect=lambda _: {
            "status": "incomplete" if self.native["State"]["Pid"] == 0 else "pending", "issues": [], "usage": []}))
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=deadline_fixture.CLOCK), \
                patch.object(self.backend, "submit", side_effect=self.seed), \
                patch("optpilot._docker_execution_supervisor.ensure_supervised"):
            self.assertEqual(fixture.broker.submit(self.intent)["status"], "running")
        self.execution_id = read_call(self.store, self.intent["call_id"])["execution_ids"][0]
        for name in ("prepare", "submit", "binding", "cancel"):
            stack.enter_context(patch.object(self.backend, name, side_effect=AssertionError(name)))
        stack.enter_context(patch("optpilot._docker_execution_supervisor.ensure_supervised", side_effect=AssertionError()))
        self.broker = GuardedCleanupBroker(self.store, **self.options)

    def seed(self, submission, request):
        name = self.backend._name(submission)
        state = {"Status": "running", "Running": True, "Paused": False, "Dead": False, "Restarting": False,
                 "Pid": 123, "StartedAt": "2026-01-01T00:00:01Z"}
        labels = {"optpilot.backend": self.backend.backend_id, "optpilot.request": request_digest(request)}
        self.native = {"Id": self.identity, "Name": "/" + name, "Image": request["image_id"], "RestartCount": 0,
            "Config": {"Labels": labels}, "HostConfig": {"RestartPolicy": {"Name": "no"}}, "Mounts": [],
            "Created": "2026-01-01T00:00:00Z", "State": state}
        release = {"submission": submission, "backend_id": self.backend.backend_id, "container_id": self.identity,
            "request_digest": request_digest(request), "deadline": request["hard_deadline"], "started_at": state["StartedAt"]}
        self.backend.journal.admit(submission, request, {"name": name, "container_id": self.identity,
            "phase": "start_intent", "host_release_intent": release, "native": self.native, "result": None,
            "cancel_requested": False, "status": {"status": "running", "uncertainty": False, "native": None}})
        return self.backend.inspect(submission, self.identity)

    def exit_native(self):
        self.native["State"].update(Status="exited", Running=False, Pid=0, ExitCode=137, FinishedAt="2026-01-01T00:00:05Z")

    def test_exact_cancel_observes_physical_stop_once_and_never_launches(self):
        self.assertFalse(hasattr(self.broker, "submit"))
        self.assertEqual(self.broker.inspect(self.intent)["status"], "running")
        def stop(container, *, authorize):
            self.assertEqual(container, self.identity)
            self.assertTrue(authorize(self.native))
            self.assertTrue(self.backend.journal.read(self.submission)["cancel_requested"])
            self.exit_native()
            return 204
        self.reader._stop_verified.side_effect = stop
        result = self.broker.cancel(self.intent, self.cancel_id)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["snapshot"]["status"], "failed")
        recovered = GuardedCleanupBroker(self.store, **self.options)
        self.assertEqual(recovered.cancel(self.intent, self.cancel_id), result)
        self.assertEqual(recovered.inspect(self.intent), result["snapshot"])
        self.reader._stop_verified.assert_called_once()
        self.assertEqual(read_execution(self.store, self.execution_id)["state"]["native"]["state"]["Pid"], 0)

    def test_lost_stop_is_observed_only_and_cannot_change_cancel_identity(self):
        def stop(container, *, authorize):
            self.assertTrue(authorize(self.native))
            raise DockerEngineStopUnconfirmed("lost reply")
        self.reader._stop_verified.side_effect = stop
        with self.assertRaises(DockerEngineStopUnconfirmed):
            self.broker.cancel(self.intent, self.cancel_id)
        other = GuardedCleanupBroker(self.store, **self.options)
        with self.assertRaises((ValueError, RuntimeError)):
            other.cancel(self.intent, self.cancel_id)
        with self.assertRaises(ValueError):
            other.cancel(self.intent, "different")
        self.assertEqual(other.inspect(self.intent)["status"], "running")
        self.exit_native()
        self.assertEqual(other.inspect(self.intent)["status"], "failed")
        self.reader._stop_verified.assert_called_once()

    def test_refuses_replacement_during_native_stop(self):
        def stop(container, *, authorize):
            authorize({**self.native, "State": {**self.native["State"], "Pid": 777}})
            self.fail("Changed PID passed the stop gate")
        self.reader._stop_verified.side_effect = stop
        with self.assertRaises(ValueError):
            self.broker.cancel(self.intent, self.cancel_id)
        self.assertFalse(self.backend.journal.read(self.submission)["cancel_requested"])

    def test_stop_ack_does_not_prove_exit_or_end_measurement_use(self):
        def accepted(container, *, authorize):
            self.assertTrue(authorize(self.native))
            return 204
        self.reader._stop_verified.side_effect = accepted
        reply = self.broker.cancel(self.intent, self.cancel_id)
        self.assertTrue(reply["accepted"])
        self.assertEqual(reply["snapshot"]["status"], "running")
        with database(self.store) as db:
            self.assertIsNone(db.execute("SELECT json_extract(use_json, '$.end') FROM evaluation_execution_uses "
                "WHERE execution_id=?", (self.execution_id,)).fetchone()[0])
        self.exit_native()
        self.assertEqual(self.broker.inspect(self.intent)["status"], "failed")
        self.assertEqual(self.broker.cancel(self.intent, self.cancel_id), reply)
        self.reader._stop_verified.assert_called_once()

    def test_missing_reverse_link_and_expired_deadline_forbid_stop(self):
        expires = read_execution(self.store, self.execution_id)["request"]["hard_deadline"]
        with patch.object(time, "time", return_value=expires), self.assertRaises(ValueError):
            self.broker.cancel(self.intent, self.cancel_id)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_calls SET execution_ids_json='[]' WHERE call_id=?", (self.intent["call_id"],))
        with self.assertRaises(ValueError):
            self.broker.inspect(self.intent)
        self.assertEqual(read_call(self.store, self.intent["call_id"])["execution_ids"], [])
        self.reader._stop_verified.assert_not_called()

    def test_rejects_changed_authority_and_unreleased_execution(self):
        for field in ("message", "submission_id", "provider_id", "connection_id"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.broker.inspect({**self.intent, field: "changed"})
        with self.assertRaises(ValueError):
            GuardedCleanupBroker(self.store, **{**self.options, "run_id": "other"}).inspect(self.intent)
        job = self.backend.journal.read(self.submission)
        for change in ({"host_release_intent": None}, {"host_release_intent": {**job["host_release_intent"], "deadline": 0}},
                       {"container_id": "e" * 64}, {"phase": "created"}):
            self.backend.journal.save(self.submission, {**job, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.broker.cancel(self.intent, self.cancel_id)
        self.reader._stop_verified.assert_not_called()


@unittest.skipUnless(os.name == "posix", "Private durable broker budget requires POSIX locks")
class MeteredBatchExecutionTests(unittest.TestCase):
    def configure(self, hard_cap=1):
        fixture = BatchExecutionTests()
        fixture.budget = {"limits": [
            {"meter": "steps", "limit": hard_cap, "enforcement": "hard", "participant": "participant"},
            {"meter": "steps", "limit": 1, "enforcement": "admission"},
        ]}
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture, self.backend, self.store = fixture, fixture.backend, fixture.store

    def hold(self):
        return find_budget_reservation(self.store, self.backend.describe()["backend_id"], self.fixture.intent["submission_id"])

    def test_lost_submit_retains_grant_and_terminal_metering_can_arrive_after_result(self):
        self.configure()
        self.backend.response_loss = True
        with self.assertRaises(OSError):
            self.fixture.broker.submit(self.fixture.intent)
        staged = self.hold()
        self.assertIsNotNone(staged["execution_id"])
        self.assertIsNone(staged["closed_at"])
        self.assertEqual(self.backend.applied, [[], [
            {"meter": "steps", "enforcement": "admission", "limit": 1},
            {"meter": "steps", "enforcement": "hard", "limit": 1},
        ]])
        self.assertEqual(self.fixture.make_broker().submit(self.fixture.intent)["result"], 0)
        self.assertIsNone(self.hold()["closed_at"])
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(self.backend.preparations, 2)
        cost = {"cost_id": "steps-one", "meter": "steps", "amount": 1, "record_ids": []}
        self.backend.final_usage = [cost]
        self.fixture.broker.reconcile_budget(self.fixture.call["evaluation_run_id"])
        self.fixture.broker.reconcile_budget(self.fixture.call["evaluation_run_id"])
        charged = self.hold()
        self.assertEqual(charged["closing"]["final_cost_ids"], ["steps-one"])
        self.assertEqual(charged["closing"]["hard_overruns"], [])
        self.assertEqual(charged["execution_id"], staged["execution_id"])
        self.assertEqual(usage_total(self.store, charged["evaluation_run_id"], "steps", participant="participant")["amount"], 1)

    def test_second_prepare_rejection_is_final_and_releases_unsubmitted_hold(self):
        self.configure()
        self.backend.reject_limited = True
        denied = self.fixture.broker.submit(self.fixture.intent)
        self.assertEqual(denied["status"], "rejected")
        self.assertEqual(self.hold()["closing"]["kind"], "preparation_rejected")
        self.assertIsNone(self.hold()["execution_id"])
        self.backend.reject_limited = False
        self.assertEqual(self.fixture.make_broker().submit(self.fixture.intent), denied)
        self.assertEqual(self.fixture.broker.inspect(self.fixture.intent), denied)
        self.assertEqual(self.backend.submissions, [])
        self.assertEqual(self.backend.preparations, 2)

    def test_capacity_rejection_never_dispatches_and_replays_the_rejection(self):
        self.configure(hard_cap=0)
        denied = self.fixture.broker.submit(self.fixture.intent)
        self.assertEqual(denied["status"], "rejected")
        self.assertEqual(self.fixture.make_broker().submit(self.fixture.intent), denied)
        self.assertIsNone(self.hold())
        self.assertEqual(self.backend.submissions, [])
        self.assertEqual(self.backend.applied, [[]])

    def test_pre_native_rejection_recovers_result_and_waits_for_explicit_zero_metering(self):
        self.configure()
        self.backend.reject_before_native, self.backend.result_loss = True, True
        with self.assertRaisesRegex(OSError, "lost submission result"):
            self.fixture.broker.submit(self.fixture.intent)
        hold = self.hold()
        execution = read_execution(self.store, hold["execution_id"])
        self.assertEqual(execution["state"]["status"], "rejected")
        self.assertIsNone(execution["backend_execution_id"])
        self.assertEqual(execution["result"]["status"], "pending")
        self.assertIsNone(hold["closed_at"])
        recovered = self.fixture.make_broker().submit(self.fixture.intent)
        self.assertEqual((recovered["status"], recovered["result_status"]), ("rejected", "unavailable"))
        self.assertEqual(len(self.backend.submissions), 1)
        self.assertEqual(self.backend.submission_results, [self.fixture.intent["submission_id"]] * 2)
        execution = read_execution(self.store, hold["execution_id"])
        self.assertEqual(execution["result"]["status"], "unavailable")
        self.assertIsNone(self.hold()["closed_at"], "Unknown metering must not become zero usage.")
        self.backend.final_usage = []
        self.fixture.broker.reconcile_budget(hold["evaluation_run_id"])
        settled = self.hold()
        self.assertIsNotNone(settled["closed_at"])
        self.assertEqual(settled["closing"]["final_cost_ids"], [])
        self.assertEqual(usage_total(self.store, hold["evaluation_run_id"], "steps", participant="participant")["amount"], 0)
        blockers = evaluation_close_blockers(self.store, hold["evaluation_run_id"])
        self.assertNotIn("Backend result acquisition is pending.", str(blockers))
        self.assertEqual(self.fixture.make_broker().inspect(self.fixture.intent), recovered)
        self.assertEqual(len(self.backend.submission_results), 2)


if __name__ == "__main__":
    unittest.main()
