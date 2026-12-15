"""Durable registration fault boundaries without native or business execution."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from optpilot import local_evaluation as local
from optpilot import local_shared_evaluation as shared
from optpilot import _local_shared_registration as storage
from optpilot import _local_shared_providers as provider_review
from optpilot._content_identity import request_digest
from optpilot._evaluation_records import register_connection
from optpilot._evaluation_requests import accept_request, reconcile_request
from optpilot._experiment_store import database, read_database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation


@unittest.skipUnless(os.name == "posix", "shared registry uses POSIX advisory locks")
class LocalSharedRegistrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-shared-registry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store, self.state = self.root / "store", self.root / "group"
        source = self.root / "source"
        source.mkdir()
        (source / "never.py").write_text("raise AssertionError('registration must never execute')\n")
        resource = freeze_directory(self.store, source)
        self.program = {"source": resource, "command": ["python3", "never.py"], "options_schema": True}
        self.function = {"source": resource, "command": ["python3", "never.py"]}
        interface = self.save("interface", "EnvironmentInterface", {"operations": {}, "events": {}})
        self.environment = {"environment_interface": interface, "implementation": self.program,
            "mode": "create", "config": {"private": "kept-private"}, "backends": {}}
        self.owner_env = self.save("owner-env", "Environment", self.environment)
        self.runtime = self.document("RuntimeSettings", {"backends": {}, "participants": {}})
        owner_ref = self.evaluation("owner-evaluation", self.owner_env)
        self.owner = self.member("owner-run", owner_ref, "owner")
        self.host = {"state_dir": str(self.state / "members/owner/controller-state/adapter"),
            "coordinator_id": "coordinator:owner-run", "resolution": {
                "format": "optpilot.callback-adapter-host.v1", "environment_version": self.owner_env,
                "configuration": {"run_id": "owner-run", "environment_version": self.owner_env},
                "program": self.program, "runtime_source": resource, "initialization_schema": True,
                "interpreter": {"path": sys.executable, "sha256": "1" * 64, "version": "fixed-test",
                    "prefix": "/fixed-test", "dependencies": {}}}}
        self.group_id = "group-original"
        self.native_guards = []
        targets = ["subprocess.Popen", "socket.socket", "optpilot.callback_adapter_runtime.CallbackAdapterHost.__init__"]
        if not getattr(self, "allow_provider_resolution", False):
            targets.extend(["optpilot.candidate_runtime.CandidateDockerBackend.__init__",
                            "optpilot.docker_execution_backend.DockerExecutionBackend.__init__"])
        for target in targets:
            guard = patch(target, side_effect=AssertionError("registration attempted native work"))
            guard.start()
            self.addCleanup(guard.stop)

    @staticmethod
    def document(kind, spec):
        return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}

    def save(self, name, kind, spec):
        return register_definition(self.store, self.document(kind, spec), artifact_id=name)["ref"]

    def evaluation(self, name, environment):
        return self.save(name, "Evaluation", {"instances": [], "participants": {}, "assignments": [],
            "environments": {"main": environment}, "procedure": self.program, "procedure_options": None,
            "permissions": self.function, "trials": {}, "budget": {"limits": []}, "report": {}})

    def member(self, run_id, ref, role):
        binding = {"adapter": self.program, "config": {"state_dir": str(self.root / run_id)}, "credentials": {}}
        return {"run_id": run_id, "evaluation_ref": ref, "runtime": deepcopy(self.runtime), "environment": "main",
            "state_dir": str(self.state / "members" / role),
            "providers": {"functions": binding, "procedure": binding, "candidate": None}}

    def create(self, **overrides):
        selected = overrides.get("owner", self.owner)
        self.attach_review(selected, "owner")
        selected["review"]["inputs"]["group_state_dir"] = str(overrides.get("state_dir", self.state))
        selected["review"]["host_binding"] = deepcopy(overrides.get("host_binding", self.host))
        selected["review"]["review_id"] = provider_review._identity(selected["review"])
        return shared.create_local_shared_registration(self.store, **{ "state_dir": self.state,
            "group_id": self.group_id, "owner": self.owner, "host_binding": self.host, **overrides})

    def status(self, **overrides):
        return shared.local_shared_registration_status(self.store,
            **{"state_dir": self.state, "group_id": self.group_id, **overrides})

    def prepare(self, peer=None):
        return shared.prepare_local_shared_member(self.store, state_dir=self.state, group_id=self.group_id,
                                                 member=self.peer if peer is None else peer)

    def commit(self, member_id=None):
        return shared.commit_local_shared_member(self.store, state_dir=self.state, group_id=self.group_id,
            expected_member_id=member_id or self.status()["peer"]["member_id"])

    def inventory(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def counts(self):
        with read_database(self.store) as db:
            return [db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                    for table in ("evaluation_runs", "evaluation_actors", "evaluation_executions", "evaluation_connections")]

    def attach_review(self, member, role):
        """Explicit synthetic reviewed identities for storage-only unit tests."""
        system = None if role == "owner" else self.system_facts
        review = {"format": provider_review.REVIEW_FORMAT, "inputs": {
            "store": str(self.store), "role": role, "run_id": member["run_id"],
            "evaluation_ref": member["evaluation_ref"], "runtime": deepcopy(member["runtime"]),
            "environment": member["environment"], "group_state_dir": str(self.state),
            "provider_state_dir": str(self.root / (role + "-providers")),
            "deployment": {"initializationSchema": True, "functions": {}},
            "owner_host_binding": None if role == "owner" else deepcopy(self.host), "system_binding": system},
            "validation": {"valid": True, "errors": []}, "support": {"valid": True, "errors": []},
            "readiness": {"valid": True, "errors": []}, "ready": True, "providers": deepcopy(member["providers"]),
            "descriptions": {"candidate": None, "functions": {"backend_id": role + "-functions"},
                             "procedure": {"backend_id": role + "-procedure"}},
            "docker_executables": {"functions": {"path": sys.executable, "sha256": "2" * 64}},
            "host_binding": deepcopy(self.host), "system_binding": system, "review_id": None}
        review["review_id"] = provider_review._identity(review)
        member["review"] = review

    def open_fixture(self):
        """Persist synthetic confirmed evidence through actual ledger APIs; no transport."""
        allocate_evaluation(self.store, self.owner["evaluation_ref"], self.runtime, run_id="owner-run")
        admit_evaluation(self.store, "owner-run", resolution={"interaction": {
            "state_dir": str(self.state / "members/owner/controller-state"),
            "coordinator_id": self.host["coordinator_id"], "host": self.host["resolution"],
            "function_backend": self.owner["providers"]["functions"],
            "procedure_backend": self.owner["providers"]["procedure"], "candidate_backend": None,
            "function_description": self.owner["review"]["descriptions"]["functions"],
            "procedure_description": self.owner["review"]["descriptions"]["procedure"], "candidate_description": None}})
        opened = accept_request(self.store, channel="adapter", scope_id="", request_id="original-open", method="open",
            params={"mode": "create", "config": self.environment["config"], "initial": None, "events": []},
            environment_version=self.owner_env, evaluation_run_id="owner-run")
        session = {"system_id": "original-system", "connection_id": "original-connection",
            "coordinator_id": self.host["coordinator_id"], "clock_mode": "external",
            "boundary": {"position": 0, "wall_time": 1, "system_time": None}}
        result = {"outcome": "ok", "value": session}
        binding = {"provider_id": "original-provider", "deployment": self.host["resolution"]}
        reconcile_request(self.store, opened["journal_id"], result)
        # This explicit synthetic transport marker is only an offline fixture.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                (encode({"adapter_transport": {"binding": binding,
                    "received": {"result_digest": request_digest(result)}}}), opened["journal_id"]))
        register_connection(self.store, open_journal_id=opened["journal_id"], resolution=binding,
            adapter_description={"configuration_schema": True, "initialization_schema": True,
                "control_schema": True, "open_modes": ["create", "connect"], "cancel_call": False, "extensions": {}})
        self.open_id = opened["journal_id"]
        self.system_facts = {"system_id": session["system_id"], "connection_id": session["connection_id"],
            "open_journal_id": self.open_id, "provider_id": binding["provider_id"],
            "coordinator_id": session["coordinator_id"], "open_result_digest": request_digest(result)}
        peer_env = self.save("peer-env", "Environment", {**self.environment,
            "mode": "connect", "config": {"system_id": "original-system"}})
        self.peer = self.member("peer-run", self.evaluation("peer-evaluation", peer_env), "peer")
        self.attach_review(self.peer, "peer")

    def fail_write(self, name, action):
        write = local._write_json
        def interrupted(directory, filename, value, **options):
            if filename == name:
                raise RuntimeError("injected interruption before " + name)
            return write(directory, filename, value, **options)
        with patch.object(local, "_write_json", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "injected interruption"):
                action()

    def test_create_is_exactly_idempotent_nonexecuting_and_redacted(self):
        before = self.counts()
        first = self.create()
        inventory = self.inventory()
        self.assertEqual(first, self.create())
        self.assertEqual(first, self.status())
        self.assertEqual(inventory, self.inventory())
        self.assertEqual(self.counts(), before)
        self.assertEqual(first["status"], "registration_only")
        self.assertEqual(first["owner"]["state"], "registered")
        self.assertNotIn("kept-private", json.dumps(first))
        self.assertNotIn("providers", json.dumps(first))

    def test_unknown_status_is_read_only_and_does_not_create_state(self):
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "intent is missing"):
            self.status()
        self.assertEqual(before, self.inventory())
        self.assertFalse(self.state.exists())

    def test_create_crash_after_registry_intent_is_visible_and_only_exact_retry_finishes(self):
        self.fail_write("group-intent.json", self.create)
        before = self.inventory()
        self.assertEqual(self.status()["phase"], "create_pending")
        self.assertIsNone(self.status()["owner"])
        self.assertEqual(before, self.inventory())
        changed = deepcopy(self.owner)
        changed["providers"]["functions"]["config"]["changed"] = True
        with self.assertRaisesRegex(ValueError, "inputs differ"):
            self.create(owner=changed)
        self.assertEqual(self.create()["phase"], "registered")

    def test_create_crash_after_claim_is_visible_and_recovers_original_claim(self):
        write = local._write_json
        def stop(directory, name, value, **kwargs):
            if directory == self.state and name == "owner.json":
                raise RuntimeError("after claim")
            return write(directory, name, value, **kwargs)
        with patch.object(local, "_write_json", side_effect=stop):
            with self.assertRaisesRegex(RuntimeError, "after claim"):
                self.create()
        pending = self.status()
        self.assertEqual(pending["owner"]["state"], "pending")
        self.assertEqual(pending["owner"]["ownership"], "owned")
        identity = pending["owner"]["member_id"]
        self.assertEqual(self.create()["owner"]["member_id"], identity)

    def test_create_crash_before_claim_keeps_original_owner_intent(self):
        with patch.object(storage, "claim_member", side_effect=RuntimeError("before claim")):
            with self.assertRaisesRegex(RuntimeError, "before claim"):
                self.create()
        status = self.status()
        self.assertEqual(status["owner"]["state"], "pending")
        self.assertEqual(status["owner"]["ownership"], "missing")
        self.assertEqual(self.create()["owner"]["member_id"], status["owner"]["member_id"])

    def test_group_and_run_identity_conflicts_fail_closed(self):
        self.create()
        for field, value in (("run_id", "other"), ("environment", "unknown"), ("runtime", {})):
            changed = deepcopy(self.owner)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.create(owner=changed)
        with self.assertRaises(ValueError):
            self.create(group_id="other-group")
        other = self.root / "other-group"
        changed = deepcopy(self.owner)
        changed["state_dir"] = str(other / "members/owner")
        host = deepcopy(self.host)
        host["state_dir"] = str(other / "members/owner/controller-state/adapter")
        changed["review"]["inputs"]["group_state_dir"] = str(other)
        changed["review"]["host_binding"] = deepcopy(host)
        changed["review"]["review_id"] = provider_review._identity(changed["review"])
        with self.assertRaisesRegex(ValueError, "another local or shared"):
            self.create(group_id="other-group", state_dir=other, owner=changed, host_binding=host)
        self.assertEqual(self.status()["phase"], "registered")

    def test_independent_local_owner_and_shared_claim_are_mutually_exclusive(self):
        self.create()
        manifest = {"store": str(self.store), "state_dir": self.owner["state_dir"], "run_id": "owner-run",
                    "evaluation_ref": self.owner["evaluation_ref"], "deployment_id": "independent"}
        with self.assertRaisesRegex(ValueError, "ownership is missing"):
            local._verify_owner(manifest)
        with self.assertRaisesRegex(ValueError, "owned by another"):
            with local._claim_owner(manifest):
                self.fail("Independent local claim accepted shared owner")
        self.open_fixture()
        self.prepare()
        foreign = {**manifest, "run_id": "peer-run", "state_dir": str(self.root / "independent-peer"),
                   "evaluation_ref": self.peer["evaluation_ref"]}
        with local._claim_owner(foreign):
            pass
        with self.assertRaisesRegex(ValueError, "another local or shared"):
            self.commit()
        self.assertEqual(self.status()["peer"]["ownership"], "conflict")

    def test_preexisting_unowned_run_cannot_be_adopted(self):
        allocate_evaluation(self.store, self.owner["evaluation_ref"], self.runtime, run_id="owner-run")
        with self.assertRaisesRegex(ValueError, "cannot be claimed"):
            self.create()
        self.assertEqual(self.status()["owner"]["ownership"], "missing")

    def test_missing_committed_owner_is_not_repaired(self):
        self.create()
        group = local._read_json(self.state / "group.json")
        intent = local._read_json(self.state / "owner.json")
        claim = storage.owner_path(group, intent) / "owner.json"
        claim.unlink()
        before = self.inventory()
        for action in (self.status, self.create):
            with self.assertRaisesRegex(ValueError, "ownership is missing"):
                action()
        self.assertEqual(before, self.inventory())

    def test_missing_committed_owner_intent_is_not_recreated(self):
        self.create()
        (self.state / "owner-intent.json").unlink()
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "intent is missing"):
            self.create()
        self.assertEqual(before, self.inventory())

    def test_group_lock_excludes_another_writer(self):
        self.create()
        with local._controller_lock(self.state):
            with self.assertRaisesRegex(ValueError, "already active"):
                self.create()
        self.assertEqual(self.create()["phase"], "registered")

    def test_peer_requires_original_confirmed_owner_then_commits_without_new_runs(self):
        self.create()
        self.open_fixture()
        before = self.counts()
        prepared = self.prepare()
        self.assertEqual(prepared["peer"]["state"], "pending")
        self.assertEqual(prepared["peer"]["ownership"], "missing")
        self.assertEqual(prepared["peer"]["system"]["provider_id"], "original-provider")
        self.assertEqual(prepared, self.prepare())
        with self.assertRaisesRegex(ValueError, "original intent"):
            self.commit("wrong-identity")
        committed = self.commit()
        self.assertEqual(committed["peer"]["state"], "registered")
        self.assertEqual(committed, self.commit())
        self.assertEqual(before, self.counts())

    def test_peer_crash_after_claim_recovers_without_replacing_identity(self):
        self.create()
        self.open_fixture()
        original = self.prepare()
        self.fail_write("peer.json", self.commit)
        self.assertEqual(self.status()["peer"]["ownership"], "owned")
        self.assertEqual(self.status()["peer"]["state"], "pending")
        self.assertEqual(self.commit()["peer"]["member_id"], original["peer"]["member_id"])

    def test_second_peer_and_changed_fixed_system_are_rejected(self):
        self.create()
        self.open_fixture()
        self.prepare()
        changed = deepcopy(self.peer)
        changed["run_id"] = "third-run"
        with self.assertRaisesRegex(ValueError, "single shared peer"):
            self.prepare(changed)
        self.assertEqual(self.status()["peer"]["run_id"], "peer-run")

    def test_peer_retry_does_not_equate_integer_float_or_boolean_inputs(self):
        self.create()
        self.open_fixture()
        self.peer["providers"]["functions"]["config"]["count"] = 1
        self.attach_review(self.peer, "peer")
        self.prepare()
        for value in (1.0, True):
            changed = deepcopy(self.peer)
            changed["providers"]["functions"]["config"]["count"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "different fixed inputs"):
                self.prepare(changed)

    def test_ledger_file_symlink_cannot_redirect_registration(self):
        original = self.store / "experiments.sqlite3"
        other = self.root / "other.sqlite3"
        original.rename(other)
        original.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            self.create()
        self.assertFalse(self.state.exists())

    def test_ledger_sidecar_symlinks_cannot_redirect_registration(self):
        other = self.root / "other-sidecar"
        other.write_bytes(b"outside ledger")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = self.store / ("experiments.sqlite3" + suffix)
            self.assertFalse(sidecar.exists())
            sidecar.symlink_to(other)
            try:
                with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "symbolic links"):
                    self.create()
                self.assertFalse(self.state.exists())
            finally:
                sidecar.unlink()
        self.assertEqual(other.read_bytes(), b"outside ledger")

    def test_missing_or_changed_open_receipt_rejects_before_peer_intent(self):
        self.create()
        self.open_fixture()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json='{}' WHERE journal_id=?", (self.open_id,))
        before = self.counts()
        with self.assertRaisesRegex(ValueError, "confirmed open receipt"):
            self.prepare()
        self.assertFalse((self.state / "peer-intent.json").exists())
        self.assertEqual(before, self.counts())

    def test_owner_closed_between_intent_and_commit_keeps_pending(self):
        self.create()
        self.open_fixture()
        self.prepare()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET disconnected_at=3 WHERE connection_id='original-connection'")
        with self.assertRaisesRegex(ValueError, "no longer available"):
            self.commit()
        self.assertEqual(self.status()["peer"]["state"], "pending")
        self.assertEqual(self.status()["peer"]["ownership"], "missing")

    def test_committed_peer_status_remains_readable_after_owner_closes(self):
        self.create()
        self.open_fixture()
        self.prepare()
        committed = self.commit()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET disconnected_at=3,termination_confirmed_at=4")
        before = self.inventory()
        self.assertEqual(self.status(), committed)
        self.assertEqual(self.commit(), committed)
        after = self.inventory()
        self.assertEqual(before, {key: value for key, value in after.items() if key in before})
        self.assertLessEqual(set(after) - set(before), {"store/experiments.sqlite3-wal", "store/experiments.sqlite3-shm"})
        self.assertEqual((self.store / "experiments.sqlite3-wal").stat().st_size, 0)

    def test_deleted_group_directory_intent_blocks_peer_commit_before_claim(self):
        self.create()
        self.open_fixture()
        prepared = self.prepare()
        (self.state / "group-intent.json").unlink()
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "original intent"):
            self.commit(prepared["peer"]["member_id"])
        self.assertEqual(before, self.inventory())

    def test_peer_evidence_drift_after_commit_is_not_silently_accepted(self):
        self.create()
        self.open_fixture()
        self.prepare()
        self.commit()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET coordinator_id='other'")
        with self.assertRaisesRegex(ValueError, "coordinator"):
            self.status()

    def test_existing_local_manifest_cannot_be_mixed_into_a_shared_group(self):
        self.state.mkdir()
        local._write_json(self.state, "launch.json", {"run_id": "unrelated-local-run"})
        with self.assertRaisesRegex(ValueError, "independent local controller"):
            self.create()
        self.assertFalse((self.state / "group-intent.json").exists())

    def test_missing_committed_peer_claim_is_not_repaired(self):
        self.create()
        self.open_fixture()
        self.prepare()
        self.commit()
        group = local._read_json(self.state / "group.json")
        peer = local._read_json(self.state / "peer.json")
        (storage.owner_path(group, peer) / "owner.json").unlink()
        before = self.inventory()
        for action in (self.commit, self.status, self.prepare):
            with self.assertRaisesRegex(ValueError, "ownership is missing"):
                action()
        self.assertEqual(before, self.inventory())

    def test_admitted_owner_provider_drift_rejected_before_peer_intent(self):
        self.create()
        self.open_fixture()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET resolution_json='{}' WHERE id='owner-run'")
        with self.assertRaisesRegex(ValueError, "host or providers"):
            self.prepare()
        self.assertFalse((self.state / "peer-intent.json").exists())

    def test_provider_numeric_type_drift_is_not_python_equality(self):
        self.owner["providers"]["functions"]["config"]["count"] = 1
        self.create()
        self.open_fixture()
        with read_database(self.store) as db:
            original = json.loads(db.execute("SELECT resolution_json FROM evaluation_runs WHERE id='owner-run'").fetchone()[0])
        for value in (True, 1.0):
            changed = deepcopy(original)
            changed["interaction"]["function_backend"]["config"]["count"] = value
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_runs SET resolution_json=? WHERE id='owner-run'", (encode(changed),))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "host or providers"):
                self.prepare()

    def test_runtime_numeric_type_drift_is_not_python_equality(self):
        binding = deepcopy(self.owner["providers"]["functions"])
        binding["config"] = {"count": 1}
        self.runtime["spec"]["backends"]["fixed-unused"] = binding
        self.owner["runtime"] = deepcopy(self.runtime)
        self.create()
        self.open_fixture()
        changed = deepcopy(self.runtime["spec"])
        changed["backends"]["fixed-unused"]["config"]["count"] = True
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET runtime_json=? WHERE id='owner-run'", (encode(changed),))
        with self.assertRaisesRegex(ValueError, "run inputs differ"):
            self.prepare()

    def close_intent(self):
        return accept_request(self.store, channel="adapter", scope_id="", request_id="original-terminate", method="close",
            params={"connection_id": "original-connection", "action": "terminate"},
            connection_id="original-connection", environment_version=self.owner_env, evaluation_run_id="owner-run")

    def test_pending_close_intent_prevents_new_peer_before_prepare(self):
        self.create()
        self.open_fixture()
        self.close_intent()
        with self.assertRaisesRegex(ValueError, "close intent"):
            self.prepare()
        self.assertFalse((self.state / "peer-intent.json").exists())

    def test_pending_close_intent_after_peer_prepare_prevents_commit(self):
        self.create()
        self.open_fixture()
        pending = self.prepare()
        self.close_intent()
        with self.assertRaisesRegex(ValueError, "close intent"):
            self.commit(pending["peer"]["member_id"])
        self.assertEqual(self.status()["peer"]["ownership"], "missing")

    def test_group_cancel_blocks_new_peer_and_pending_commit(self):
        self.create()
        self.open_fixture()
        directory = self.state / "driver"
        directory.mkdir()
        local._write_json(directory, "group-cancel.json", {"format": "cancel-intent"})
        with self.assertRaisesRegex(ValueError, "cancellation prevents"):
            self.prepare()
        (directory / "group-cancel.json").unlink()
        pending = self.prepare()
        local._write_json(directory, "owner-cancel.json", {"format": "cancel-intent"})
        with self.assertRaisesRegex(ValueError, "cancellation prevents"):
            self.commit(pending["peer"]["member_id"])
        self.assertEqual(self.status()["peer"]["ownership"], "missing")

    def test_committed_peer_retries_survive_durable_group_cancel(self):
        self.create()
        self.open_fixture()
        self.prepare()
        original = self.commit()
        directory = self.state / "driver"
        directory.mkdir()
        local._write_json(directory, "group-cancel.json", {"format": "cancel-intent"})
        self.assertEqual(self.prepare(), original)
        self.assertEqual(self.commit(), original)

    def test_saved_provider_description_must_match_review(self):
        self.create()
        self.open_fixture()
        with read_database(self.store) as db:
            resolution = json.loads(db.execute("SELECT resolution_json FROM evaluation_runs WHERE id='owner-run'").fetchone()[0])
        resolution["interaction"]["function_description"]["backend_id"] = "changed"
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET resolution_json=? WHERE id='owner-run'", (encode(resolution),))
        with self.assertRaisesRegex(ValueError, "host or providers"):
            self.prepare()

    def test_symlinked_state_and_owner_ancestors_are_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.state.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            self.create()
        self.state.unlink()
        (self.store / ".local-evaluation-owners").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            self.create()

    def test_two_contenders_cannot_register_one_run_in_different_groups(self):
        def register(index):
            state = self.root / ("race-" + str(index))
            member, host = deepcopy(self.owner), deepcopy(self.host)
            member["state_dir"] = str(state / "members/owner")
            host["state_dir"] = str(state / "members/owner/controller-state/adapter")
            self.attach_review(member, "owner")
            member["review"]["inputs"]["group_state_dir"] = str(state)
            member["review"]["host_binding"] = deepcopy(host)
            member["review"]["review_id"] = provider_review._identity(member["review"])
            try:
                self.create(group_id="race-" + str(index), state_dir=state, owner=member, host_binding=host)
                return "registered"
            except ValueError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(register, (1, 2)))
        self.assertEqual(sorted(results), ["registered", "rejected"])


if __name__ == "__main__":
    unittest.main()
