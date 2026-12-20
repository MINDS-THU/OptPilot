"""Shared driver fault boundaries using real storage and offline provider doubles."""

from copy import deepcopy
from types import SimpleNamespace
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

import test_local_shared_registration as fixture
from optpilot import _local_shared_driver as driver
from optpilot import _local_shared_registration as storage
from optpilot import local_evaluation as local
from optpilot._evaluation_requests import accept_request, lookup_request
from optpilot._experiment_store import database, read_database, transaction
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation, read_evaluation


class LocalSharedDriverTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.LocalSharedRegistrationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.create()
        self.gate = driver._Gate(self.f.store, self.f.state, self.f.group_id)
        self.events = []
        self.procedures = {}
        self.resolver = patch.object(driver, "_resolve", side_effect=self.resolve)
        self.resolve_mock = self.resolver.start()
        self.addCleanup(self.resolver.stop)

    def resolve(self, group, intent):
        role = intent["role"]
        procedure = self.procedures.setdefault(role, Mock())
        procedure.cancel.side_effect = lambda identity: self.events.append(("cancel", role, identity))
        return deepcopy(intent["member"]["review"]), (None, Mock(), procedure)

    def resume(self, **kwargs):
        return driver.resume_shared_group(self.f.store, state_dir=self.f.state, group_id=self.f.group_id,
            poll_seconds=0.001, **kwargs)

    def status(self):
        return driver.shared_driver_status(self.f.store, state_dir=self.f.state, group_id=self.f.group_id)

    def cancel(self, role=None):
        return driver.request_shared_cancel(self.f.store, state_dir=self.f.state, group_id=self.f.group_id, role=role)

    def peer(self, *, committed=True):
        self.open_owner()
        self.f.prepare()
        if committed:
            self.f.commit()
        self.gate = driver._Gate(self.f.store, self.f.state, self.f.group_id)
        return self.gate.committed("peer")

    def open_owner(self):
        owner = self.gate.committed("owner")
        allocate_evaluation(self.f.store, self.f.owner["evaluation_ref"], self.f.runtime, run_id="owner-run")
        driver._write_startup(self.gate.group, self.f.state, owner)
        self.f.open_fixture()

    def runner(self, store, evaluation, runtime, **kwargs):
        intent = kwargs["member_intent"]
        role = intent["role"]
        self.assertIsNotNone(driver._startup(self.gate.group, self.gate.directory, intent))
        self.assertEqual(kwargs["run_id"], intent["member"]["run_id"])
        if role == "owner":
            self.assertEqual(kwargs["approved_host_resolution"], self.gate.group["host_binding"]["resolution"])
            host = SimpleNamespace(provider_id="original-provider")
        else:
            self.assertNotIn("approved_host_resolution", kwargs)
            host = kwargs["shared_host"]
        self.events.append(("start", role))
        runner = SimpleNamespace(host=host, procedure_execution_id=role + "-execution", procedure_backend=kwargs["procedure_backend"])
        runner.close = lambda: self.events.append(("close", role))
        runner.step = lambda: self.events.append(("step", role))
        return runner

    def test_status_does_not_create_driver_files_or_contact_providers(self):
        before = self.f.inventory()
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIsNone(status["members"]["owner"]["evaluation"])
        self.assertFalse((self.f.state / "driver").exists())
        self.assertEqual(before, self.f.inventory())
        self.resolve_mock.assert_not_called()

    def test_pause_before_start_never_allocates_or_cancels(self):
        result = self.resume(cancel_event=lambda: True)
        self.assertIsNone(result["members"]["owner"]["evaluation"])
        self.assertIsNone(result["cancel"])
        self.resolve_mock.assert_not_called()

    def test_cancel_before_effects_rejects_original_run_without_native_review(self):
        first = self.cancel()
        self.assertIsNone(first["cancel"]["settled_at"])
        result = self.resume()
        run = result["members"]["owner"]["evaluation"]
        self.assertIsNotNone(run["launch_rejected_at"])
        self.assertIsNone(run["admitted_at"])
        self.assertIsNone(result["members"]["owner"]["startup"])
        self.assertIsNotNone(result["cancel"]["settled_at"])
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])
        self.resolve_mock.assert_not_called()
        self.assertEqual(self.resume()["members"]["owner"]["evaluation"], run)

    def test_cancel_unknown_peer_and_bad_role_leave_no_intent(self):
        for role in ("peer", "other"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.cancel(role)
        self.assertFalse((self.f.state / "driver").exists())

    def test_review_drift_cannot_allocate_or_write_startup(self):
        def drift(group, intent):
            review, providers = self.resolve(group, intent)
            review["docker_executables"]["functions"]["sha256"] = "3" * 64
            return review, providers
        self.resolve_mock.side_effect = drift
        with self.assertRaisesRegex(ValueError, "approved review"):
            self.resume()
        self.assertEqual(self.f.counts(), [0, 0, 0, 0])
        self.assertIsNone(self.status()["members"]["owner"]["startup"])

    def test_allocation_crash_recovers_same_identity_before_startup(self):
        allocate = driver.allocate_evaluation
        def crash(*args, **kwargs):
            allocate(*args, **kwargs)
            raise RuntimeError("after allocation")
        with patch.object(driver, "allocate_evaluation", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "after allocation"):
                self.resume()
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])
        self.assertIsNone(self.status()["members"]["owner"]["startup"])
        self.cancel("owner")
        self.resume()
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])
        self.assertIsNotNone(self.status()["members"]["owner"]["evaluation"]["launch_rejected_at"])

    def test_startup_crash_cannot_be_rewritten_as_safe_rejection(self):
        with patch.object(driver, "_Runner", side_effect=RuntimeError("uncertain host startup")):
            with self.assertRaisesRegex(RuntimeError, "uncertain host startup"):
                self.resume()
        original = (self.f.state / "driver/owner-startup.json").read_bytes()
        self.cancel("owner")
        with patch.object(driver, "_Runner", side_effect=RuntimeError("recover original host")) as make:
            with self.assertRaisesRegex(RuntimeError, "recover original host"):
                self.resume()
        self.assertEqual(make.call_args.kwargs["run_id"], "owner-run")
        self.assertEqual(original, (self.f.state / "driver/owner-startup.json").read_bytes())
        run = read_evaluation(self.f.store, "owner-run")
        self.assertIsNone(run["launch_rejected_at"])
        self.assertIsNone(run["sealed_at"])
        self.assertIsNone(self.status()["members"]["owner"]["cancel"]["settled_at"])

    def test_one_driver_lock_does_not_occupy_registration_lock(self):
        directory = driver._driver_path(self.f.state, create=True)
        with local._controller_lock(directory):
            self.assertTrue(self.status()["controller"]["active"])
            with self.gate.locked():
                self.assertEqual(self.f.status()["phase"], "registered")
            with self.assertRaisesRegex(ValueError, "already active"):
                self.resume(cancel_event=lambda: True)
            self.cancel("owner")

    def test_pending_peer_does_not_block_owner_close_intent(self):
        self.peer(committed=False)
        self.assertFalse(self.gate.peer_active())
        coordinator = self.coordinator("owner")
        result = coordinator.adapter_request("close", {"connection_id": "original-connection", "action": "terminate"},
            identity="original-shared-close", connection="original-connection")
        self.assertEqual(result["method"], "close")
        with self.assertRaisesRegex(ValueError, "close intent"):
            self.f.commit()

    def coordinator(self, role):
        value = object.__new__(driver._Coordinator)
        value._group_gate, value._member_intent = self.gate, self.gate.committed(role)
        value.store, value.run_id = self.f.store, value._member_intent["member"]["run_id"]
        with read_database(self.f.store) as db:
            value.environment_version = storage.fixed_member(db, value._member_intent["member"],
                role=role, directory=self.f.state)[0]
        return value

    def test_committed_peer_blocks_owner_close_without_creating_close_intent(self):
        self.peer()
        owner = self.coordinator("owner")
        with self.assertRaisesRegex(driver._WaitForPeer, "committed peer"):
            owner.adapter_request("close", {"connection_id": "original-connection", "action": "terminate"},
                identity="blocked-owner-close", connection="original-connection")
        with read_database(self.f.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE request_id='blocked-owner-close'").fetchone()[0], 0)

    def test_peer_cannot_terminate_owner_system(self):
        self.peer()
        peer = self.coordinator("peer")
        with self.assertRaisesRegex(ValueError, "only disconnects"):
            peer.adapter_request("close", {"connection_id": "original-connection", "action": "terminate"},
                identity="peer-never-terminate", connection="original-connection")

    def test_cancelled_unstarted_peer_no_longer_blocks_owner_close(self):
        peer = self.peer()
        self.cancel("peer")
        self.assertTrue(driver._reject_unstarted(self.gate, peer))
        self.assertFalse(self.gate.peer_active())
        request = self.coordinator("owner").adapter_request("close",
            {"connection_id": "original-connection", "action": "terminate"},
            identity="after-peer-rejected", connection="original-connection")
        self.assertIsNone(request["terminal"])

    def test_shared_peer_uses_owner_host_and_pause_only_closes_transports(self):
        self.peer()
        seen = []
        def factory(*args, **kwargs):
            result = self.runner(*args, **kwargs)
            seen.append(result)
            return result
        with patch.object(driver, "_Runner", side_effect=factory):
            result = self.resume(cancel_event=lambda: ("step", "owner") in self.events)
        self.assertIs(seen[0].host, seen[1].host)
        self.assertEqual(self.events, [("start", "owner"), ("start", "peer"), ("step", "peer"),
            ("step", "owner"), ("close", "peer"), ("close", "owner")])
        self.assertIsNone(result["cancel"])
        for procedure in self.procedures.values():
            procedure.cancel.assert_not_called()

    def test_new_peer_can_commit_while_driver_is_active(self):
        self.open_owner()
        def factory(*args, **kwargs):
            result = self.runner(*args, **kwargs)
            if kwargs["member_intent"]["role"] == "owner":
                def step():
                    self.events.append(("step", "owner"))
                    if self.gate.committed("peer") is None:
                        self.f.prepare()
                        self.f.commit()
                result.step = step
            return result
        with patch.object(driver, "_Runner", side_effect=factory):
            self.resume(cancel_event=lambda: ("step", "peer") in self.events)
        self.assertIn(("start", "peer"), self.events)

    def test_group_cancellation_recovers_started_members_and_cancels_peer_first(self):
        self.peer()
        for role in ("owner", "peer"):
            intent = self.gate.committed(role)
            member = intent["member"]
            allocate_evaluation(self.f.store, member["evaluation_ref"], member["runtime"], run_id=member["run_id"])
            driver._write_startup(self.gate.group, self.f.state, intent)
        self.cancel()
        execution = {"state": {"status": "running", "uncertainty": True}, "backend_execution_id": "original-process"}
        with patch.object(driver, "_Runner", side_effect=self.runner), patch.object(driver, "read_execution", return_value=execution):
            result = self.resume(cancel_event=lambda: ("step", "owner") in self.events)
        self.assertLess(self.events.index(("cancel", "peer", "original-process")), self.events.index(("cancel", "owner", "original-process")))
        self.assertIsNone(result["cancel"]["settled_at"])
        self.assertTrue(all(member["evaluation"]["sealed_at"] is None for member in result["members"].values()))

    def test_unknown_terminal_procedure_is_cancelled_again_without_sealing(self):
        runner = SimpleNamespace(procedure_execution_id="original-execution", procedure_backend=Mock())
        with patch.object(driver, "read_execution", return_value={
                "state": {"status": "cancelled", "uncertainty": True}, "backend_execution_id": "original-process"}):
            driver._cancel_procedure(self.f.store, runner)
            driver._cancel_procedure(self.f.store, runner)
        self.assertEqual(runner.procedure_backend.cancel.call_count, 2)
        self.assertEqual(self.f.counts(), [0, 0, 0, 0])

    def test_failed_peer_start_releases_owner_transport_and_retains_original_startup(self):
        self.peer()
        def factory(*args, **kwargs):
            if kwargs["member_intent"]["role"] == "peer":
                raise RuntimeError("peer admission uncertain")
            return self.runner(*args, **kwargs)
        with patch.object(driver, "_Runner", side_effect=factory):
            with self.assertRaisesRegex(RuntimeError, "peer admission uncertain"):
                self.resume()
        self.assertIn(("close", "owner"), self.events)
        self.assertIsNotNone(self.status()["members"]["peer"]["startup"])
        self.assertIsNone(self.status()["members"]["peer"]["evaluation"]["launch_rejected_at"])

    def test_default_runner_factories_keep_existing_implementations(self):
        runner = object.__new__(InteractionEvaluationRunner)
        runner.generators = None
        with patch("optpilot._interaction_runner.InteractionCoordinator", return_value="coordinator") as factory:
            self.assertEqual(runner._make_coordinator("store", "run", candidates="candidate"), "coordinator")
            factory.assert_called_once_with("store", "run", candidates="candidate")
        services = runner._make_services(SimpleNamespace(store="store", run_id="run"))
        self.assertIs(type(services), InteractionProcedureServices)
        self.assertIsNone(services.generators)

    def test_cleanup_close_uses_original_request_before_dispatch(self):
        self.peer(committed=False)
        runner = object.__new__(driver._Runner)
        runner._owns_host, runner.store, runner.run_id = True, self.f.store, "owner-run"
        runner.coordinator = self.coordinator("owner")
        connection = {"connection_id": "original-connection", "system_id": "original-system", "termination_confirmed_at": None}
        self.assertEqual(runner._connection_close_action(connection), "terminate")
        with read_database(self.f.store) as db:
            row = db.execute("SELECT journal_id FROM evaluation_requests WHERE request_id=?",
                ("batch:cleanup:owner-run:original-connection",)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(lookup_request(self.f.store, row[0])["terminal"])

    def test_missing_startup_for_admitted_run_is_not_repaired_or_cancelled(self):
        self.open_owner()
        (self.f.state / "driver/owner-startup.json").unlink()
        for action in (self.status, self.resume):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(ValueError, "startup intent is missing"):
                action()
        self.assertFalse((self.f.state / "driver/owner-startup.json").exists())
        self.resolve_mock.assert_not_called()
        self.assertIsNone(read_evaluation(self.f.store, "owner-run")["launch_rejected_at"])

    def test_missing_startup_with_host_state_cannot_be_safely_rejected(self):
        path = self.f.state / "members/owner/controller-state"
        path.mkdir(parents=True)
        (path / "adapter-started").write_text("possible authored effects")
        with self.assertRaisesRegex(ValueError, "startup intent is missing"):
            self.resume()
        self.assertFalse((self.f.state / "driver/owner-startup.json").exists())
        self.assertEqual(self.f.counts(), [0, 0, 0, 0])
        self.resolve_mock.assert_not_called()

    def test_close_replay_preserves_original_id_without_regranting_new_join(self):
        self.peer(committed=False)
        coordinator = self.coordinator("owner")
        params = {"connection_id": "original-connection", "action": "terminate"}
        original = coordinator.adapter_request("close", params, identity="close-original", connection="original-connection")
        replay = coordinator.adapter_request("close", params, identity="close-original", connection="original-connection")
        self.assertEqual(original["journal_id"], replay["journal_id"])
        with self.assertRaisesRegex(ValueError, "close intent"):
            self.f.commit()

    def test_peer_open_intent_replays_after_close_but_fresh_open_is_rejected(self):
        self.peer()
        peer = self.coordinator("peer")
        allocate_evaluation(self.f.store, self.f.peer["evaluation_ref"], self.f.runtime, run_id="peer-run")
        params = {"mode": "connect", "config": {"system_id": "original-system"}, "initial": None, "events": []}
        original = peer.adapter_request("open", params, identity="peer-original-open")
        self.f.close_intent()
        replay = peer.adapter_request("open", params, identity="peer-original-open")
        self.assertEqual(original["journal_id"], replay["journal_id"])
        with self.assertRaisesRegex(ValueError, "close intent"):
            peer.adapter_request("open", params, identity="peer-fresh-open")

    def test_owner_close_service_returns_pending_for_original_peer_wait(self):
        self.peer()
        services = object.__new__(driver._Services)
        services.coordinator = self.coordinator("owner")
        with patch.object(services, "_check"), patch.object(InteractionProcedureServices, "close_system",
                side_effect=driver._WaitForPeer("original peer")):
            result = services.close_system(self.f.store, "original-service",
                {"connection_id": "original-connection", "action": "terminate"})
        self.assertEqual(result["outcome"], "unconfirmed")

    def test_close_intent_is_saved_under_registration_lock_without_dispatch(self):
        self.open_owner()
        coordinator = self.coordinator("owner")
        original = InteractionCoordinator.adapter_request
        checked = []
        def inside(value, *args, **kwargs):
            with self.assertRaisesRegex(ValueError, "already active"):
                with local._controller_lock(self.gate.directory):
                    self.fail("registration lock not held")
            checked.append(True)
            return original(value, *args, **kwargs)
        with patch.object(InteractionCoordinator, "adapter_request", inside), patch.object(coordinator, "dispatch",
                side_effect=AssertionError("intent creation dispatched")):
            coordinator.adapter_request("close", {"connection_id": "original-connection", "action": "terminate"},
                identity="locked-close", connection="original-connection")
        self.assertEqual(checked, [True])

    def test_driver_waits_for_short_registration_lock_and_continues(self):
        holding, release, acquired = Event(), Event(), Event()
        errors = []
        def register():
            try:
                with local._controller_lock(self.gate.directory):
                    holding.set()
                    release.wait(2)
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=register)
        thread.start()
        self.assertTrue(holding.wait(1))
        def unlock():
            release.set()
        # The first failed acquisition must release its registry lock before retry.
        with patch.object(driver.time, "sleep", side_effect=lambda _: unlock()):
            with self.gate.locked():
                acquired.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(acquired.is_set())

    def test_registration_lock_deadline_does_not_wait_indefinitely(self):
        with local._controller_lock(self.gate.directory):
            with patch.object(driver.time, "monotonic", side_effect=[0, 6]), patch.object(driver.time, "sleep") as sleep:
                with self.assertRaisesRegex(ValueError, "already active"):
                    with self.gate.locked():
                        self.fail("busy registration lock accepted")
                sleep.assert_not_called()
        # The partially acquired registry lock must have been released.
        with self.gate.locked():
            pass

    def test_business_value_error_inside_lock_is_not_retried_or_swallowed(self):
        with patch.object(self.gate, "read", wraps=self.gate.read) as read, patch.object(driver.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "already active"):
                with self.gate.locked():
                    raise ValueError("This Evaluation controller is already active.")
            self.assertEqual(read.call_count, 1)
            sleep.assert_not_called()
        with self.gate.locked():
            pass

    def service_request(self, role, params):
        member = self.gate.committed(role)["member"]
        run = allocate_evaluation(self.f.store, member["evaluation_ref"], member["runtime"], run_id=member["run_id"])
        if run["admitted_at"] is None:
            descriptions = member["review"]["descriptions"]
            provenance = {"state_dir": member["state_dir"] + "/controller-state", "coordinator_id": self.f.host["coordinator_id"],
                "host": self.f.host["resolution"], "function_backend": member["providers"]["functions"],
                "procedure_backend": member["providers"]["procedure"], "candidate_backend": None,
                "function_description": descriptions["functions"], "procedure_description": descriptions["procedure"],
                "candidate_description": None}
            if role == "peer":
                provenance["shared_host"] = {"state_dir": self.f.host["state_dir"], "provider_id": "original-provider"}
            driver._write_startup(self.gate.group, self.f.state, self.gate.committed(role))
            run = admit_evaluation(self.f.store, member["run_id"], resolution={"interaction": provenance})
        return accept_request(self.f.store, channel="service", scope_id=run["procedure_run_id"], actor_run_id=run["procedure_run_id"],
            request_id="original-service-close", method="close_system", params=params, evaluation_run_id=member["run_id"])

    def test_original_close_service_waits_for_peer_then_retries_same_adapter_intent(self):
        peer = self.peer()
        coordinator = self.coordinator("owner")
        coordinator.refresh_advances = lambda: True
        coordinator.refresh_candidate_services = lambda: True
        coordinator.refresh_calls = Mock()
        dispatched = []
        def dispatch(journal_id):
            with self.gate.locked():
                dispatched.append(journal_id)
            return lookup_request(self.f.store, journal_id)
        coordinator.dispatch = dispatch
        services = driver._Services(coordinator)
        params = {"connection_id": "original-connection", "action": "terminate"}
        service = self.service_request("owner", params)
        first = services.close_system(self.f.store, service["journal_id"], params)
        self.assertEqual(first["outcome"], "unconfirmed")
        self.assertIn("peer", first["error"]["message"])
        self.assertEqual(dispatched, [])
        self.cancel("peer")
        self.assertTrue(driver._reject_unstarted(self.gate, peer))
        for _ in range(2):
            result = services.close_system(self.f.store, service["journal_id"], params)
            self.assertEqual(result["outcome"], "unconfirmed")
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[0], dispatched[1])
        child = lookup_request(self.f.store, dispatched[0])
        self.assertEqual(child["parent_journal_id"], service["journal_id"])
        self.assertEqual(child["step_key"], "close")
        self.assertIsNone(child["terminal"])

    def test_peer_terminate_service_is_rejected_before_adapter_request(self):
        self.peer()
        coordinator = self.coordinator("peer")
        services = driver._Services(coordinator)
        params = {"connection_id": "original-connection", "action": "terminate"}
        service = self.service_request("peer", params)
        with patch.object(coordinator, "adapter_request", side_effect=AssertionError("peer attempted termination")):
            result = services.close_system(self.f.store, service["journal_id"], params)
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["error"]["code"], "shared_close_action")

    def test_empty_identity_parent_fallback_reuses_exact_original_request(self):
        self.open_owner()
        coordinator = self.coordinator("owner")
        params = {"connection_id": "original-connection", "action": "terminate"}
        service = self.service_request("owner", params)
        first = coordinator.adapter_request("close", params, parent=service["journal_id"], step="close", connection="original-connection")
        retry = coordinator.adapter_request("close", params, identity="", parent=service["journal_id"], step="close", connection="original-connection")
        self.assertEqual(first["journal_id"], retry["journal_id"])
        with self.assertRaisesRegex(ValueError, "request identity"):
            coordinator.adapter_request("close", params, identity="", connection="original-connection")

    def test_saved_startup_cannot_reallocate_deleted_original_run(self):
        owner = self.gate.committed("owner")
        allocate_evaluation(self.f.store, self.f.owner["evaluation_ref"], self.f.runtime, run_id="owner-run")
        driver._write_startup(self.gate.group, self.f.state, owner)
        with database(self.f.store) as db, transaction(db):
            db.execute("DELETE FROM evaluation_runs WHERE id='owner-run'")
        with self.assertRaisesRegex(ValueError, "startup run is missing"):
            self.resume()
        self.assertEqual(self.f.counts(), [0, 0, 0, 0])
        self.resolve_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
