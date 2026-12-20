"""Guarded Adapter admission, identity binding and observe-only recovery."""

from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from _batch_real_fixture import build_batch_job_shop
import test_docker_execution_deadline as deadline
import test_evaluation_measurements as measurement_fixture
from test_function_runtime import BackendDouble, raw_output
from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._batch_services import BatchProcedureServices
from optpilot._evaluation_budget_reservations import BudgetAdmissionRejected
from optpilot._evaluation_execution_deadlines import prepare_guarded
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._evaluation_measurements import read_measurement, request_measurement_close, stage_control_change, start_measurement
from optpilot._evaluation_requests import accept_request, lookup_request
from optpilot._experiment_store import database, transaction
from optpilot._guarded_batch_adapter import (
    GuardedAdapterDeployment, _CleanupTransport, _RecoveryHost, _deadline, _input, _same_incarnation, _verified,
    confirm_guarded_measurement, finish_guarded_measurement,
    reconcile_guarded_adapter, reconnect_guarded_adapter,
)
from optpilot.adapter_runtime import AdapterMethod, AdapterRuntime
from optpilot.definition_resources import freeze_directory
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import (
    admit_candidate, admit_evaluation, allocate_evaluation, read_candidate_run, record_actor_state,
)
from optpilot.procedure_services import ProcedureServiceGateway, procedure_service_resolution
from optpilot.sdk.batch_adapter import BatchAdapter
from optpilot.sdk.protocol import decode_json, encode_json


class Fixture:
    def configure(self, seconds=60, *, dependencies=None, compose=None, command=None):
        self.store = self.root / "store"
        self.backend = DockerExecutionBackend(self.root / "adapter", resource_store=self.store, image_id=self.image,
            hard_wall_time=True, native_engine_reads=True, timeout_seconds=240)
        self.simulation = DockerExecutionBackend(self.root / "simulation", resource_store=self.store, image_id=self.image)
        self.fixture = build_batch_job_shop(self.store, backend_binding=self.simulation.binding, compose_environment=compose,
            adapter_program=lambda source: {"source": source, "options_schema": {"type": "null"},
                "command": command or ["python", "-m", "optpilot._batch_adapter_guarded"]},
            budget_limits=[{"meter": "wall_time_seconds", "limit": seconds, "enforcement": "hard"}])
        if dependencies is None:
            dependencies = self.root / "dependencies"
            dependencies.mkdir()
        self.launch = GuardedAdapterDeployment(self.backend, freeze_directory(self.store, dependencies))
        self.environment = self.fixture["refs"]["environment"]
        self.run_id = allocate_evaluation(self.store, self.fixture["refs"]["evaluation"], self.fixture["runtime"])["id"]
        self.scope = {"run_id": self.run_id, "environment_version": self.environment}
        self.resolution = self.launch.resolve(self.store, self.environment, self.scope, self.fixture["schemas"]["problem"])
        batch = {"host": self.resolution, "state_dir": str(self.root / "controller"),
                 "coordinator_id": "coordinator:" + self.run_id}
        self.run = admit_evaluation(self.store, self.run_id, resolution={"batch": batch})
        self.deadline = _deadline(self.store, self.run_id)

    def activate(self):
        from optpilot._batch_execution import BatchExecutionBroker
        def bind(provider, deployment):
            return BatchExecutionBroker(self.store, environment_version=self.environment, provider_id=provider,
                deployment=deployment, coordinator_id="coordinator:" + self.run_id, backend=self.simulation)
        return self.launch.activate(self.store, self.run_id, state_dir=self.root / "controller" / "adapter", broker_factory=bind)


@unittest.skipUnless(os.name == "posix", "Native provider uses POSIX deployment locks")
class GuardedAdapterTests(Fixture, unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.image = deadline.IMAGE
        self.configure()

    def prepared(self, *, changed_deadline=False, changed_source=False):
        value = _input(self.store, self.run_id, self.resolution)
        if changed_source:
            value["stdin"]["state_dir"] = "/elsewhere"
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_qualified_hard_clock_basis",
                return_value=deadline.CLOCK):
            baseline = self.backend.prepare(value, [])
            ready = prepare_guarded(self.backend, self.backend.prepare, value, baseline, self.deadline + int(changed_deadline))
        execution = prepare_execution(self.store, submission_id="adapter:" + self.run_id,
            backend_binding=self.resolution["backend_binding"], backend_description=self.backend.describe(),
            input=value, prepared=ready, links=[{"kind": "evaluation_run", "id": self.run_id}])
        return execution["execution_id"]

    def test_unqualified_or_expired_launch_never_submits(self):
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "submit") as submit:
            with self.assertRaises(BudgetAdmissionRejected):
                self.activate()
            with patch.object(time, "time", return_value=self.deadline), self.assertRaises(BudgetAdmissionRejected):
                self.activate()
            submit.assert_not_called()

    def test_ordinary_backend_cannot_be_substituted(self):
        with self.assertRaises(ValueError):
            GuardedAdapterDeployment(self.simulation, self.launch.dependencies)

    def test_adapter_cannot_extend_clock_on_recovery(self):
        identity = self.prepared(changed_deadline=True)
        with patch.object(self.backend, "inspect") as inspect, self.assertRaises(ValueError):
            reconcile_guarded_adapter(self.store, self.run_id, identity, self.backend)
        inspect.assert_not_called()

    def test_changed_bootstrap_cannot_reconcile(self):
        with self.assertRaises(ValueError):
            _verified(self.store, self.run_id, self.prepared(changed_source=True), self.backend)

    def test_absent_native_record_does_not_start_or_settle_anything(self):
        identity = self.prepared()
        execution = _verified(self.store, self.run_id, identity, self.backend)
        self.assertEqual(execution["request"]["hard_deadline"], self.run["admitted_at"] + 60)
        with patch.object(self.backend, "inspect") as inspect, patch.object(self.backend, "submit") as submit:
            self.assertFalse(reconcile_guarded_adapter(self.store, self.run_id, identity, self.backend))
            inspect.assert_not_called()
            submit.assert_not_called()

    def test_ambiguous_exit_never_closes_execution(self):
        identity = self.prepared()
        job = _verified(self.store, self.run_id, identity, self.backend)
        state = {"status": "succeeded", "uncertainty": False, "native": {"exit_code": 0}, "backend_execution_id": "a" * 64}
        with patch.object(self.backend.journal, "read", return_value={**job, "container_id": "a" * 64}), patch.object(
                self.backend, "inspect", return_value=state), patch.object(self.backend, "submission_result") as result:
            self.assertFalse(reconcile_guarded_adapter(self.store, self.run_id, identity, self.backend))
            result.assert_not_called()

    def test_identical_id_cannot_mask_a_restarted_provider(self):
        execution = _verified(self.store, self.run_id, self.prepared(), self.backend)
        identity = "3" * 64
        offer = {"submission": execution["submission_id"], "backend_id": self.backend.backend_id,
                 "container_id": identity, "request_digest": execution["request_digest"],
                 "deadline": self.deadline, "started_at": "initial-start"}
        native = {"State": {"StartedAt": "initial-start"}, "Created": "original"}
        job = {"container_id": identity, "native": native, "host_release_intent": offer}
        state = {"status": "succeeded", "backend_execution_id": identity,
                 "native": {"created_at": native["Created"], "state": dict(native["State"])}}
        self.assertTrue(_same_incarnation(execution, job, state))
        for change in ({"started_at": "later"}, {"deadline": self.deadline + 1}, {"request_digest": "changed"}):
            self.assertFalse(_same_incarnation(execution, {**job, "host_release_intent": {**offer, **change}}, state))
        state["native"]["state"]["StartedAt"] = "later"
        self.assertFalse(_same_incarnation(execution, job, state))

    def original(self):
        self.execution_id = self.prepared()
        identity = "3" * 64
        name = self.backend._name("adapter:" + self.run_id)
        state = {"StartedAt": "start", "Status": "running", "Pid": 111, "Running": True, "Paused": False,
                 "Restarting": False, "Dead": False}
        status = {"status": "running", "backend_execution_id": identity, "uncertainty": False,
                  "native": {"state": state, "created_at": "original", "image_id": self.image}}
        execution = update_execution(self.store, self.execution_id, state=status)
        offer = {"submission": execution["submission_id"], "backend_id": self.backend.backend_id,
                 "container_id": identity, "request_digest": execution["request_digest"],
                 "deadline": self.deadline, "started_at": "start"}
        labels = {"optpilot.backend": self.backend.backend_id, "optpilot.request": execution["request_digest"]}
        self.native = {"Id": identity, "Name": "/" + name, "Image": self.image, "State": state, "Created": "original",
            "Config": {"Labels": labels}, "HostConfig": {"RestartPolicy": {"Name": "no"}}, "RestartCount": 0, "Mounts": []}
        self.job = {"name": name, "request": execution["request"], "container_id": identity, "phase": "start_intent",
                    "status": status, "native": self.native, "host_release_intent": offer, "cancel_requested": False}
        root = self.root / "controller" / "adapter"
        root.mkdir(parents=True)
        self.lock = root / ".host.lock"
        self.lock.touch()
        self.manifest = root / "guarded-provider.json"
        methods = ("describe", "open", "poll", "set_access", "submit_call", "inspect_call", "cancel_call", "close")
        self.ready = {"provider_id": "original", "methods": {
            name: {"params_schema": {}, "value_schema": {}} for name in methods}}
        self.manifest.write_bytes(encode_json({"execution_id": self.execution_id, "container": identity,
            "ready": self.ready, "lock": [self.lock.stat().st_dev, self.lock.stat().st_ino]}))
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        for name in ("prepare", "submit", "binding", "_connect"):
            mocks.enter_context(patch.object(self.backend, name, side_effect=AssertionError(name)))
        mocks.enter_context(patch("optpilot._guarded_batch_adapter.ensure_supervised", side_effect=AssertionError()))
        mocks.enter_context(patch("subprocess.Popen", side_effect=AssertionError("unexpected launch")))
        mocks.enter_context(patch.object(self.backend.journal, "read", return_value=self.job))
        mocks.enter_context(patch.object(self.backend.journal, "endpoint_identity", return_value={"daemon_id": "old"}))
        self.inspect = mocks.enter_context(patch.object(self.backend, "_inspect", return_value=self.native))

    def reconnect(self, **options):
        return reconnect_guarded_adapter(self.store, self.run_id, self.execution_id, self.backend, **options)

    def test_recovery_cannot_compete_for_or_replace_original_lock(self):
        import fcntl

        self.original()
        with self.lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError), self.reconnect():
                self.fail()
            self.lock.rename(self.lock.with_suffix(".old"))
            with self.assertRaises(FileNotFoundError), self.reconnect():
                self.fail()
            self.assertFalse(self.lock.exists())
            self.lock.touch()
            with self.assertRaisesRegex(ValueError, "ownership lock"), self.reconnect():
                self.fail()
        self.inspect.assert_not_called()

    def test_recovery_requires_original_release_and_current_native_identity(self):
        self.original()
        release = self.job.pop("host_release_intent")
        with self.assertRaises(ValueError), self.reconnect():
            self.fail()
        self.job["host_release_intent"] = {**release, "deadline": self.deadline + 1}
        with self.assertRaises(ValueError), self.reconnect():
            self.fail()
        self.job["host_release_intent"] = release
        with patch.object(time, "time", return_value=self.deadline), self.assertRaises(BudgetAdmissionRejected), self.reconnect():
            self.fail()
        self.inspect.assert_not_called()
        for change in ({"StartedAt": "later"}, {"Pid": 112}, {"Status": "paused", "Paused": True},
                       {"Status": "exited", "Running": False, "Pid": 0}):
            self.inspect.return_value = {**self.native, "State": {**self.native["State"], **change}}
            with self.subTest(change=change), self.assertRaises(ValueError), self.reconnect():
                self.fail()
        self.assertEqual(self.inspect.call_count, 4)
        self.manifest.unlink()
        with self.assertRaises(FileNotFoundError), self.reconnect():
            self.fail()
        self.assertFalse(self.manifest.exists())

    def test_recovery_checks_handshake_before_exposing_any_broker(self):
        self.original()
        broker = Mock()
        def mismatch(host):
            host._handle("ready", {**self.ready, "provider_id": "other"})
        with patch.object(_RecoveryHost, "_connect_clients", mismatch), self.assertRaisesRegex(
                ValueError, "provider or method"), self.reconnect(broker_factory=broker):
            self.fail()
        broker.assert_not_called()

    def test_recovery_transport_only_allows_existing_connection_cleanup(self):
        self.original()
        before = self.manifest.read_bytes()
        def handshake(host):
            self.assertEqual(host._connection_job(), self.job)
            host._handle("ready", self.ready)
        with patch.object(_RecoveryHost, "_connect_clients", handshake), ExitStack() as stack, self.reconnect() as host:
            with self.assertRaises(BlockingIOError), self.reconnect():
                self.fail()
            for method in ("bootstrap", "broker.submit", "broker.inspect", "broker.cancel"):
                with self.assertRaises(ValueError):
                    host._handle(method, {})
            self.assertFalse(hasattr(host, "_activate"))
            self.assertFalse(hasattr(host, "process"))
            r1, w1 = os.pipe()
            r2, w2 = os.pipe()
            for fd in (r1, w2):
                stack.callback(os.close, fd)
            host._public = SimpleNamespace(stdin=os.fdopen(w1, "wb"), stdout=os.fdopen(r2, "rb"), stderr=None)
            runtime = host.attach()
            self.assertEqual(set(runtime.methods), {"poll", "inspect_call", "cancel_call", "close", "set_access"})
            request = {"channel": "adapter", "environment_version": self.environment, "evaluation_run_id": self.run_id,
                       "connection_id": "c", "method": "close", "params": {"connection_id": "c", "action": "terminate"}}
            with self.assertRaises(ValueError):
                runtime._check_request(request)
            host._connections = {"c": "s"}
            host._calls = {("c", "call")}
            for method, extra in (("poll", {"after": None, "limit": 1}), ("close", {"action": "terminate"}),
                                  ("inspect_call", {"call_id": "call"}), ("cancel_call", {"call_id": "call", "cancel_id": "x"})):
                self.assertIs(runtime._check_request({**request, "method": method, "params": {
                    "connection_id": "c", **extra}}), runtime.methods[method])
            for change in ({"method": "open"}, {"method": "submit_call"}, {"method": "set_access"}, {"method": "advance"},
                           {"evaluation_run_id": "other"}, {"params": {"connection_id": "c", "action": "disconnect"}},
                           {"method": "inspect_call", "params": {"connection_id": "c", "call_id": "other"}}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    runtime._check_request({**request, **change})
        self.assertEqual(self.manifest.read_bytes(), before)


@unittest.skipUnless(os.name == "posix", "AdapterRuntime uses POSIX streams")
class GuardedMeasurementTests(unittest.TestCase):
    """Actual SDK dispatcher, wire pins and ledger, with a synthetic permission backend."""

    def transport(self, *, recovery=False):
        r, w = os.pipe()
        rr, ww = os.pipe()
        def relay():
            with os.fdopen(r, "rb") as reader, os.fdopen(ww, "wb", buffering=0) as writer:
                for line in reader:
                    request = decode_json(line)
                    self.sent.append(request)
                    writer.write(encode_json(self.sdk.dispatcher.dispatch(request)) + b"\n")
        worker = threading.Thread(target=relay, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        methods = {name: AdapterMethod(**{k: v for k, v in method.contract().items() if k != "mode"})
                   for name, method in self.sdk.methods.items()}
        cls = _CleanupTransport if recovery else AdapterRuntime
        runtime = cls(self.store, provider_id=self.sdk.provider_id, deployment=self.host.deployment,
            environment_version=self.environment, methods=methods, reader=os.fdopen(rr, "rb"),
            writer=os.fdopen(w, "wb"), **({"owner": self.owner} if recovery else {}))
        self.addCleanup(runtime.close)
        return runtime

    def setUp(self):
        f = measurement_fixture.EvaluationMeasurementTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store, self.sent = f.store, []
        self.environment = f.fixture.save_environment("private", mode="create")
        f.evaluation_doc["spec"]["environments"] = {"lab": self.environment}
        version = f.save(f.evaluation_doc, "batch")
        self.run = "guarded-measure"
        owner = "coordinator:" + self.run
        self.sdk = BatchAdapter(f.fixture.root / "sdk", deployment={}, coordinator_id=owner,
            operation="work", arguments_schema=True, result_schema=True, initialization_schema=True,
            config=None, broker=Mock())
        self.host = SimpleNamespace(provider_id=self.sdk.provider_id, deployment={},
            session_metadata=self.sdk.session_metadata, acknowledge=self.sdk.acknowledge)
        runtime = measurement_fixture.document("RuntimeSettings", {"backends": {}, "participants": {}})
        allocate_evaluation(self.store, version, runtime, run_id=self.run)
        self.coordinator = BatchMeasurementCoordinator(self.store, self.run, environment_version=self.environment,
            coordinator_id=owner, host=self.host, transport=self.transport(), function_backend=None)
        services = BatchProcedureServices(self.coordinator).definitions()
        backend = BackendDouble(f)
        backend.output = raw_output("true")
        resolution = procedure_service_resolution(self.store, services, evaluation_version=version, permission_backend=backend)
        self.actor = admit_evaluation(self.store, self.run, resolution={"procedure_services": resolution})["procedure_run_id"]
        gateway = ProcedureServiceGateway(self.store, self.run, services, backend)
        opened = gateway.dispatch(self.actor, {"id": "open", "method": "open_system",
            "params": {"environment": "lab", "initial": None, "events": []}})
        self.assertEqual(opened["outcome"], "ok", opened)
        self.cid = opened["value"]["connection_id"]
        self.candidate = admit_candidate(self.store, self.run, "participant", f.candidate, f.task)["id"]
        self.request = {"id": "measure-original", "method": "measure", "params": {"request": f.request(
            submission_id="pending", connection_id=self.cid, candidate_run_id=self.candidate)}}
        def start(identity):
            self.identity = identity
            measurement = read_measurement(self.store, identity)
            self.assignment = measurement["assignments"][0]["assignment_id"]
            self.assertTrue(self.coordinator._control(measurement, measurement["assignments"][0], True))
            return start_measurement(self.store, identity, coordinator_id=owner, boundary=self.coordinator.poll(self.cid))
        with patch.object(self.coordinator, "advance", side_effect=start):
            reply = gateway.dispatch(self.actor, self.request)
        self.assertEqual(reply["error"]["code"], "pending", reply)
        with database(self.store) as db:
            self.journal = db.execute("SELECT journal_id FROM evaluation_requests WHERE request_id='measure-original'").fetchone()[0]
        self.coordinator.transport.close()
        self.owner = SimpleNamespace(run_id=self.run, environment_version=self.environment, deadline=time.time() + 90,
            _closed=False, _finishing=False, _connections={self.cid}, _assignments={(self.cid, self.assignment)})
        self.coordinator.transport = self.transport(recovery=True)
        self.sent.clear()
        self.execution = prepare_execution(self.store, submission_id="procedure-original",
            backend_binding=backend.binding(self.store), backend_description=backend.describe(),
            input=None, prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "evaluation_run", "id": self.run}, {"kind": "program_run", "id": self.actor}])

    def stop(self):
        identity = self.execution["execution_id"]
        update_execution(self.store, identity, state={"status": "succeeded", "uncertainty": False,
            "backend_execution_id": "procedure", "native": {"exit_code": 0}})
        record_actor_state(self.store, self.actor, {"status": "succeeded", "uncertainty": False,
            "execution_ids": [identity], "candidates": None})

    def finish(self):
        return finish_guarded_measurement(self.coordinator, self.identity, reason="failed")

    def confirm(self):
        return confirm_guarded_measurement(self.coordinator, self.identity)

    def test_revoke_and_complete_pending_measure_once_without_dispatching_new_work(self):
        self.assertFalse(self.finish())  # Still owned by the live procedure.
        self.stop()
        self.assertFalse(self.confirm())
        with patch.object(self.coordinator, "advance", side_effect=AssertionError()), patch(
                "optpilot.procedure_services.run_computation", side_effect=AssertionError()):
            self.assertTrue(self.finish())
            self.assertIsNone(lookup_request(self.store, self.journal)["terminal"])
            self.assertTrue(self.confirm())
        measurement = read_measurement(self.store, self.identity)
        self.assertEqual(measurement["status"], "failed")
        self.assertIsNotNone(measurement["end"])
        assignment, = measurement["assignments"]
        self.assertEqual((assignment["active"], assignment["revision"], assignment["pending_journal_id"]), (False, 2, None))
        self.assertIsNotNone(read_candidate_run(self.store, self.candidate)["closed_at"])
        self.assertEqual([r["method"] for r in self.sent], ["set_access", "poll", "set_access", "poll"])
        self.assertIs(self.sent[0]["params"]["active"], False)
        self.assertEqual(self.sent[0], self.sent[2])
        before = lookup_request(self.store, self.journal)
        self.assertEqual(before["terminal"], {"outcome": "ok", "value": self.identity})
        self.sent.clear()
        self.assertTrue(self.finish())
        self.assertTrue(self.confirm())
        self.assertEqual(lookup_request(self.store, self.journal), before)
        self.assertFalse(self.sent)
        self.assertFalse(self.sdk.broker.mock_calls)

    def test_lost_revocation_ack_reuses_the_original_revision(self):
        self.stop()
        with patch.object(self.host, "acknowledge", side_effect=ConnectionError("lost receipt")):
            with self.assertRaises(ConnectionError):
                self.finish()
        self.assertFalse(self.confirm())
        self.assertTrue(self.finish())
        self.assertTrue(self.confirm())
        self.assertEqual({r["id"] for r in self.sent if r["method"] == "set_access"},
                         {"batch:control:" + self.assignment + ":2"})

    def test_wrong_service_proof_and_dispatch_fence(self):
        self.stop()
        with database(self.store) as db, transaction(db):
            db.execute("""UPDATE evaluation_requests SET progress_json=json_set(progress_json,
                '$.procedure_service.handler_dispatched',json('false')) WHERE journal_id=?""", (self.journal,))
        self.assertFalse(self.finish())
        with database(self.store) as db, transaction(db):
            db.execute("""UPDATE evaluation_requests SET progress_json=json_set(progress_json,
                '$.procedure_service.handler_dispatched',json('true'),'$.procedure_service.permissions_computation_id',
                (SELECT computation_id FROM evaluation_computations WHERE cause_journal_id<>?))
                WHERE journal_id=?""", (self.journal, self.journal))
        with self.assertRaisesRegex(ValueError, "permission"):
            self.finish()
        self.assertFalse(self.sent)
        self.assertIsNone(lookup_request(self.store, self.journal)["terminal"])

    def test_ambiguous_service_id_cannot_select_a_reply(self):
        accept_request(self.store, channel="service", scope_id=self.actor, actor_run_id=self.actor,
            evaluation_run_id=self.run, request_id="another-measure", method="measure", params=self.request["params"])
        self.stop()
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.finish()
        self.assertFalse(self.sent)
        self.assertIsNone(lookup_request(self.store, self.journal)["terminal"])

    def test_missing_revocation_wire_receipt_blocks_service_confirmation(self):
        self.stop()
        self.assertTrue(self.finish())
        with database(self.store) as db, transaction(db):
            db.execute("""UPDATE evaluation_requests SET progress_json=json_remove(progress_json,
                '$.adapter_transport.received') WHERE channel='adapter' AND request_id=?""",
                ("batch:control:" + self.assignment + ":2",))
        with self.assertRaisesRegex(ValueError, "control receipt"):
            self.confirm()
        self.assertIsNone(lookup_request(self.store, self.journal)["terminal"])

    def test_transport_refuses_grants_unstaged_changes_and_nonclosing_revocation(self):
        self.stop()
        params = {"connection_id": self.cid, "assignment_id": self.assignment,
                  "expected_revision": 1, "active": False, "control": None}
        request = self.coordinator.adapter_request("set_access", params, connection=self.cid,
            identity="batch:control:" + self.assignment + ":2")
        check = self.coordinator.transport._check_request
        with self.assertRaises(ValueError):
            check(request)
        stage_control_change(self.store, self.assignment, adapter_journal_id=request["journal_id"],
                             coordinator_id=self.coordinator.coordinator_id)
        with self.assertRaises(ValueError):
            check(request)
        request_measurement_close(self.store, self.identity, "failed", coordinator_id=self.coordinator.coordinator_id)
        self.assertIsNotNone(check(request))
        for change in ({"active": True}, {"expected_revision": 0}, {"assignment_id": "other"}, {"control": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check({**request, "params": {**params, **change}})
        self.assertFalse(self.sent)
