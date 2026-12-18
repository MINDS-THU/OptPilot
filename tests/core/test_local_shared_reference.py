"""Owner evidence and reviewed registration recovery; no native execution."""
import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Thread, current_thread
import unittest
from unittest.mock import patch

from optpilot import local_shared_evaluation as shared
from optpilot import _local_shared_registration as storage
from optpilot._evaluation_requests import accept_request, reconcile_request
from optpilot._experiment_store import database, encode, transaction
from optpilot.evaluation_ledger import allocate_evaluation
import test_local_shared_registration as fixture_module


class SharedReferenceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture_module.LocalSharedRegistrationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.create()
        self.arguments = {"state_dir": self.f.state, "group_id": self.f.group_id}

    def inventory(self):
        # mode=ro may create empty WAL / SHM coordination files. It must not
        # change database/WAL content or any registration/controller file.
        return {key: value for key, value in self.f.inventory().items()
                if not key.endswith("experiments.sqlite3-shm")
                and not (key.endswith("experiments.sqlite3-wal")
                         and (self.f.root / key).stat().st_size == 0)}

    def reference(self):
        return shared.local_shared_owner_reference(self.f.store, **self.arguments)

    def opened_driver_fixture(self):
        """Pair the synthetic admitted run with its required startup identity."""
        from optpilot import local_evaluation as local
        from optpilot import _local_shared_driver as driver

        self.f.open_fixture()
        group = json.loads((self.f.state / "group.json").read_text())
        intent = json.loads((self.f.state / "owner.json").read_text())
        local._write_json(driver._driver_path(self.f.state, create=True), "owner-startup.json", {
            "format": driver._START_FORMAT, "registration_id": group["registration_id"],
            "member_id": intent["member_id"], "run_id": self.f.owner["run_id"],
            "review_id": self.f.owner["review"]["review_id"], "started_at": local._now(),
        }, exclusive=True)

    def writer(self, action):
        """Commit through a separate thread/connection without inheriting the reader."""
        errors = []

        def run():
            try:
                self.assertIsNone(storage._status_read.get())
                action()
            except BaseException as error:
                errors.append(error)

        worker = Thread(target=run, daemon=True)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), "offline writer did not finish")
        if errors:
            raise errors[0]

    def publish_owner_startup(self):
        from optpilot import _local_shared_driver as driver

        gate = driver._Gate(self.f.store, self.f.state, self.f.group_id)
        with gate.locked():
            intent = gate.committed("owner")
            member = intent["member"]
            allocate_evaluation(self.f.store, member["evaluation_ref"], member["runtime"], run_id=member["run_id"])
            driver._write_startup(gate.group, gate.directory, intent)

    def test_missing_open_and_missing_group_do_not_repair_or_execute(self):
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "admitted"):
            self.reference()
        with self.assertRaisesRegex(ValueError, "intent is missing"):
            shared.local_shared_owner_reference(self.f.store, state_dir=self.f.root / "absent", group_id="absent")
        self.assertEqual(self.inventory(), before)

    def test_confirmed_owner_reference_is_original_and_read_only(self):
        self.f.open_fixture()
        before = self.inventory()
        result = self.reference()
        self.assertEqual(result["system"], self.f.system_facts)
        self.assertEqual(result["host_binding"], self.f.host)
        self.assertEqual(result["owner"]["environment_ref"], self.f.owner_env)
        self.assertEqual(before, self.inventory())

    def test_owner_lookup_rejects_wrong_receipt_digest_and_provider_binding(self):
        self.f.open_fixture()
        for update in ({"adapter_transport": {}}, {"adapter_transport": {
                "binding": {"provider_id": "different", "deployment": self.f.host["resolution"]},
                "received": {"result_digest": self.f.system_facts["open_result_digest"]}}}):
            with database(self.f.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(update), self.f.open_id))
            with self.assertRaisesRegex(ValueError, "confirmed open receipt"):
                self.reference()

    def test_pending_close_and_durable_cancel_forbid_new_reference(self):
        self.f.open_fixture()
        accept_request(self.f.store, channel="adapter", scope_id="", request_id="close-original",
            method="close", params={"connection_id": "original-connection", "action": "terminate"},
            environment_version=self.f.owner_env, evaluation_run_id="owner-run", connection_id="original-connection")
        with self.assertRaisesRegex(ValueError, "close intent"):
            self.reference()
        group = json.loads((self.f.state / "group.json").read_text())
        self.assertEqual(storage.confirmed_owner_system(group, require_open=False), self.f.system_facts)

    def test_member_reference_checks_fixed_selection_without_rewriting(self):
        self.f.open_fixture()
        arguments = {**self.arguments, "evaluation_ref": self.f.peer["evaluation_ref"],
                     "runtime": self.f.runtime, "environment": "main"}
        before = self.inventory()
        result = shared.local_shared_peer_reference(self.f.store, **arguments)
        self.assertTrue(result["matches"])
        self.assertEqual(before, self.inventory())
        wrong = self.f.save("wrong-env", "Environment", {**self.f.environment, "mode": "connect", "config": {"system_id": "wrong"}})
        wrong_evaluation = self.f.evaluation("wrong-eval", wrong)
        before = self.inventory()
        result = shared.local_shared_peer_reference(self.f.store, **{**arguments, "evaluation_ref": wrong_evaluation})
        self.assertTrue(result["supported"])
        self.assertFalse(result["matches"])
        self.assertEqual(before, self.inventory())

    def test_reviewed_owner_exact_retry_skips_provider_reinspection(self):
        review = self.f.owner["review"]
        with patch.object(shared, "_resolve_review", side_effect=AssertionError("provider reinspection")):
            result = shared.create_reviewed_local_shared_registration(self.f.store, **self.arguments,
                review=review, expected_review_id=review["review_id"])
        self.assertEqual(result["phase"], "registered")
        with self.assertRaisesRegex(ValueError, "scope"):
            shared.create_reviewed_local_shared_registration(self.f.store, **self.arguments,
                review=review, expected_review_id="different")

    def test_new_reviewed_peer_resolves_once_and_retry_survives_owner_close(self):
        self.f.open_fixture()
        review = self.f.peer["review"]
        with patch.object(shared, "_resolve_review") as resolve:
            first = shared.prepare_reviewed_local_shared_member(self.f.store, **self.arguments,
                review=review, expected_review_id=review["review_id"])
            self.assertEqual(resolve.call_count, 1)
        self.f.commit()
        accept_request(self.f.store, channel="adapter", scope_id="", request_id="close-original",
            method="close", params={"connection_id": "original-connection", "action": "terminate"},
            environment_version=self.f.owner_env, evaluation_run_id="owner-run", connection_id="original-connection")
        with patch.object(shared, "_resolve_review", side_effect=AssertionError("provider reinspection")):
            result = shared.prepare_reviewed_local_shared_member(self.f.store, **self.arguments,
                review=review, expected_review_id=review["review_id"])
        self.assertEqual(result["peer"]["member_id"], first["peer"]["member_id"])
        self.assertEqual(result["peer"]["state"], "registered")

    def test_combined_status_is_read_only_and_omits_private_member_inputs(self):
        before = self.inventory()
        status = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(status["phase"], "registered")
        self.assertIsNone(status["owner"]["evaluation"])
        self.assertFalse(status["controller"]["active"])
        self.assertEqual(before, self.inventory())
        for private in ("runtime", "system", "review", "provider", "kept-private", "state_dir"):
            self.assertNotIn(private, json.dumps(status))

    def test_status_reuses_exact_fixed_members_and_matches_uncached_facts(self):
        self.opened_driver_fixture()
        self.f.prepare()
        self.f.commit()
        before = self.inventory()
        validate = storage._validate_runtime_settings
        with patch.object(storage, "_validate_runtime_settings", wraps=validate) as repeated:
            expected = shared._controller_status(self.f.store, **self.arguments)
        with patch.object(storage, "_validate_runtime_settings", wraps=validate) as checked:
            actual = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(actual, expected)
        self.assertEqual(checked.call_count, 2)
        self.assertGreater(repeated.call_count, checked.call_count)
        self.assertIsNone(storage._status_read.get())
        self.assertEqual(before, self.inventory())

    def test_status_rejects_linked_database_files_before_opening_snapshot(self):
        foreign = self.f.root / "foreign-file"
        foreign.write_bytes(b"must not be opened")
        for index, suffix in enumerate(("", "-journal", "-wal", "-shm")):
            with self.subTest(suffix=suffix):
                store = self.f.root / ("linked-store-" + str(index))
                store.mkdir()
                (store / ("experiments.sqlite3" + suffix)).symlink_to(foreign)
                with patch.object(storage, "_read_database", side_effect=AssertionError("opened before path checks")) as opened:
                    with self.assertRaisesRegex(ValueError, "symbolic links"):
                        shared.local_shared_controller_status(store, **self.arguments)
                opened.assert_not_called()
                self.assertIsNone(storage._status_read.get())
        self.assertEqual(foreign.read_bytes(), b"must not be opened")

    def test_later_status_rechecks_resource_corruption_and_does_not_cache_failure(self):
        shared.local_shared_controller_status(self.f.store, **self.arguments)
        resource = self.f.program["source"]["ref"]
        with database(self.f.store) as db, transaction(db):
            original = db.execute("SELECT bytes FROM blobs WHERE id=?", (resource,)).fetchone()[0]
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corrupted", resource))
        try:
            with self.assertRaises(ValueError):
                shared.local_shared_controller_status(self.f.store, **self.arguments)
            self.assertIsNone(storage._status_read.get())
        finally:
            with database(self.f.store) as db, transaction(db):
                db.execute("UPDATE blobs SET bytes=? WHERE id=?", (original, resource))
        self.assertEqual(shared.local_shared_controller_status(self.f.store, **self.arguments)["phase"], "registered")

    def test_cached_members_keep_exact_inputs_and_return_independent_values(self):
        with storage.status_snapshot(self.f.store), storage.read_database(self.f.store) as db:
            first = storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state)
            first[1]["config"]["private"] = "changed-return-value"
            again = storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state)
            self.assertEqual(again[1]["config"], self.f.environment["config"])
            changed = deepcopy(self.f.owner)
            changed["providers"]["functions"]["config"]["new"] = True
            with self.assertRaisesRegex(ValueError, "exact successful provider review"):
                storage.fixed_member(db, changed, role="owner", directory=self.f.state)
            self.assertEqual(storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state), again)
        self.assertIsNone(storage._status_read.get())

    def test_status_keeps_one_snapshot_and_the_next_poll_sees_committed_updates(self):
        self.opened_driver_fixture()
        with storage.status_snapshot(self.f.store):
            first = shared.local_shared_controller_status(self.f.store, **self.arguments)
            with database(self.f.store) as db, transaction(db):
                db.execute("UPDATE evaluation_runs SET report_revision=report_revision+1 WHERE id='owner-run'")
            same_snapshot = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(first, same_snapshot)
        latest = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(latest["owner"]["evaluation"]["report_revision"],
                         first["owner"]["evaluation"]["report_revision"] + 1)

    def test_cached_member_rechecks_state_path_identity_on_every_read(self):
        member_state = Path(self.f.owner["state_dir"])
        self.assertFalse(member_state.exists())
        foreign = self.f.root / "foreign-member-state"
        foreign.mkdir()
        with storage.status_snapshot(self.f.store), storage.read_database(self.f.store) as db:
            expected = storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state)
            member_state.parent.mkdir(exist_ok=True)
            member_state.symlink_to(foreign, target_is_directory=True)
            try:
                with self.assertRaisesRegex(ValueError, "symbolic links"):
                    storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state)
            finally:
                member_state.unlink()
            self.assertEqual(storage.fixed_member(db, self.f.owner, role="owner", directory=self.f.state), expected)
        self.assertIsNone(storage._status_read.get())

    def test_status_restarts_after_concurrent_original_startup_with_a_new_cache(self):
        from optpilot import _local_shared_driver as driver

        original, validate = driver.shared_driver_status, storage._validate_runtime_settings
        main = current_thread()
        calls, validations = [], []

        def status(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                self.writer(self.publish_owner_startup)
            return original(*args, **kwargs)

        def checked(*args, **kwargs):
            if current_thread() is main:
                validations.append(True)
            return validate(*args, **kwargs)

        with patch.object(driver, "shared_driver_status", status), patch.object(storage, "_validate_runtime_settings", checked):
            result = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(validations), 2)
        self.assertIsNotNone(result["owner"]["evaluation"]["allocated_at"])
        self.assertIsNone(result["owner"]["evaluation"]["admitted_at"])
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])
        self.assertIsNone(storage._status_read.get())

    def test_status_restarts_when_peer_definitions_are_newer_than_its_snapshot(self):
        self.opened_driver_fixture()
        before = self.f.counts()
        original = shared._member_state
        main, published = current_thread(), []

        def publish_peer():
            environment = self.f.save("late-peer-env", "Environment", {**self.f.environment,
                "mode": "connect", "config": {"system_id": "original-system"}})
            ref = self.f.evaluation("late-peer-evaluation", environment)
            member = self.f.member("late-peer-run", ref, "peer")
            self.f.attach_review(member, "peer")
            prepared = self.f.prepare(member)
            self.f.commit(prepared["peer"]["member_id"])
            published.append(ref)

        def member_state(group, directory, role, **kwargs):
            if role == "peer" and current_thread() is main and not published:
                self.writer(publish_peer)
            return original(group, directory, role, **kwargs)

        with patch.object(shared, "_member_state", member_state):
            result = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(result["peer"]["evaluation_ref"], published[0])
        self.assertEqual(result["peer"]["state"], "registered")
        self.assertEqual(result["peer"]["run_id"], "late-peer-run")
        self.assertIsNone(result["peer"]["evaluation"])
        self.assertEqual(self.f.counts(), before)
        self.assertIsNone(storage._status_read.get())

    def test_status_retry_is_bounded_and_does_not_hide_a_deleted_original_run(self):
        from optpilot import _local_shared_driver as driver

        self.publish_owner_startup()
        with database(self.f.store) as db, transaction(db):
            db.execute("DELETE FROM evaluation_runs WHERE id='owner-run'")
        original, calls = driver.shared_driver_status, []

        def status(*args, **kwargs):
            calls.append(True)
            self.writer(lambda: self.f.evaluation("unrelated-" + str(len(calls)), self.f.owner_env))
            return original(*args, **kwargs)

        with patch.object(driver, "shared_driver_status", status):
            with self.assertRaisesRegex(ValueError, "Original shared startup run is missing"):
                shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.f.counts(), [0, 0, 0, 0])
        self.assertIsNone(storage._status_read.get())

    def test_status_does_not_retry_missing_original_run_without_an_external_commit(self):
        from optpilot import _local_shared_driver as driver

        self.publish_owner_startup()
        with database(self.f.store) as db, transaction(db):
            db.execute("DELETE FROM evaluation_runs WHERE id='owner-run'")
        before = self.inventory()
        with patch.object(driver, "shared_driver_status", wraps=driver.shared_driver_status) as checked:
            with self.assertRaisesRegex(ValueError, "Original shared startup run is missing"):
                shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(checked.call_count, 1)
        self.assertEqual(before, self.inventory())
        self.assertIsNone(storage._status_read.get())

    def test_nested_status_does_not_replace_its_callers_snapshot_after_a_race(self):
        from optpilot import _local_shared_driver as driver

        original = driver.shared_driver_status

        def status(*args, **kwargs):
            self.writer(self.publish_owner_startup)
            return original(*args, **kwargs)

        with storage.status_snapshot(self.f.store), storage.read_database(self.f.store) as db:
            context = storage._status_read.get()
            with patch.object(driver, "shared_driver_status", status):
                with self.assertRaisesRegex(ValueError, "Original shared startup run is missing"):
                    shared.local_shared_controller_status(self.f.store, **self.arguments)
            self.assertIs(storage._status_read.get(), context)
            self.assertTrue(db.in_transaction)
            self.assertIsNone(db.execute("SELECT id FROM evaluation_runs WHERE id='owner-run'").fetchone())
        self.assertIsNone(storage._status_read.get())
        result = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertIsNotNone(result["owner"]["evaluation"]["allocated_at"])

    def test_status_retry_rechecks_path_scope_before_opening_another_snapshot(self):
        from optpilot import _local_shared_driver as driver

        original_read, original_status = storage._read_database, driver.shared_driver_status
        main, opened = current_thread(), []
        foreign, link = self.f.root / "foreign-sidecar", self.f.store / "experiments.sqlite3-journal"
        foreign.write_bytes(b"untouched")

        @contextmanager
        def read(store):
            is_status = current_thread() is main
            if is_status:
                opened.append(True)
            try:
                with original_read(store) as db:
                    yield db
            finally:
                if is_status and len(opened) == 1:
                    link.symlink_to(foreign)

        def status(*args, **kwargs):
            self.writer(self.publish_owner_startup)
            return original_status(*args, **kwargs)

        try:
            with patch.object(storage, "_read_database", read), patch.object(driver, "shared_driver_status", status):
                with self.assertRaisesRegex(ValueError, "symbolic links"):
                    shared.local_shared_controller_status(self.f.store, **self.arguments)
            self.assertEqual(len(opened), 1)
            self.assertEqual(foreign.read_bytes(), b"untouched")
            self.assertIsNone(storage._status_read.get())
        finally:
            link.unlink(missing_ok=True)

    def test_status_version_baseline_stays_with_the_already_pinned_transaction(self):
        original = storage._read_database
        main, opened = current_thread(), []

        @contextmanager
        def read(store):
            with original(store) as db:
                if current_thread() is main:
                    opened.append(True)
                    if len(opened) == 1:
                        # validate_schema has already read/pinned the snapshot;
                        # the status helper has not yet sampled data_version.
                        self.writer(self.publish_owner_startup)
                yield db

        with patch.object(storage, "_read_database", read):
            result = shared.local_shared_controller_status(self.f.store, **self.arguments)
        self.assertEqual(len(opened), 2)
        self.assertIsNotNone(result["owner"]["evaluation"]["allocated_at"])
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])
        self.assertIsNone(storage._status_read.get())

    def test_never_started_group_cancel_settles_without_provider_resolution(self):
        with patch("optpilot._local_shared_driver._resolve", side_effect=AssertionError("provider resolution")):
            result = shared.request_local_shared_controller_cancel(self.f.store, **self.arguments)
        self.assertIsNotNone(result["cancel"]["settled_at"])
        self.assertIsNotNone(result["owner"]["evaluation"]["launch_rejected_at"])
        self.assertEqual(self.f.counts(), [1, 0, 0, 0])

    def test_ambiguous_second_owner_connection_fails_closed(self):
        self.f.open_fixture()
        opened = accept_request(self.f.store, channel="adapter", scope_id="", request_id="second-open", method="open",
            params={"mode": "create", "config": self.f.environment["config"], "initial": None, "events": []},
            environment_version=self.f.owner_env, evaluation_run_id="owner-run")
        terminal = {"outcome": "ok", "value": {"system_id": "second-system", "connection_id": "second-connection",
            "coordinator_id": self.f.host["coordinator_id"], "clock_mode": "external",
            "boundary": {"position": 0, "wall_time": 1, "system_time": None}}}
        reconcile_request(self.f.store, opened["journal_id"], terminal)
        binding = {"provider_id": "second-provider", "deployment": self.f.host["resolution"]}
        from optpilot._content_identity import request_digest
        with database(self.f.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode({
                "adapter_transport": {"binding": binding, "received": {"result_digest": request_digest(terminal)}}}),
                opened["journal_id"]))
        from optpilot._evaluation_records import register_connection
        register_connection(self.f.store, open_journal_id=opened["journal_id"],
            resolution=binding,
            adapter_description={"configuration_schema": True, "initialization_schema": True,
                "control_schema": True, "open_modes": ["create", "connect"], "cancel_call": False, "extensions": {}})
        with self.assertRaisesRegex(ValueError, "one original owner"):
            self.reference()


if __name__ == "__main__":
    unittest.main()
