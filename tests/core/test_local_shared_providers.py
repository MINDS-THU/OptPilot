"""Exact shared provider review with real bindings and offline native readiness."""

from copy import deepcopy
import os
import sys
import unittest
from unittest.mock import patch

from optpilot import _local_shared_providers as providers
from optpilot import _local_shared_registration as storage
from optpilot import local_shared_evaluation as shared
from optpilot import local_evaluation as local
from optpilot._experiment_store import database, read_database, transaction
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend
import test_local_shared_registration as registration_fixture


@unittest.skipUnless(os.name == "posix", "local shared review requires POSIX")
class LocalSharedProviderTests(unittest.TestCase):
    def setUp(self):
        self.fixture = registration_fixture.LocalSharedRegistrationTests()
        self.fixture.allow_provider_resolution = True
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.store, self.state = self.fixture.root, self.fixture.store, self.fixture.state
        self.python = {"executable": sys.executable, "sha256": "1" * 64, "version": "offline-fixed",
                       "implementation": "cpython", "prefix": sys.prefix, "platform": "offline", "packages": []}
        for target, result in (("optpilot.procedure_runtime._python_identity", self.python),
                               ("optpilot.docker_execution_backend.DockerExecutionBackend.prepare", {"ready": True}),
                               ("optpilot.candidate_runtime.CandidateDockerBackend.prepare", {"ready": True})):
            context = patch(target, return_value=result)
            context.start()
            self.addCleanup(context.stop)
        for target in ("optpilot.docker_execution_backend.DockerExecutionBackend._connect",
                       "optpilot.docker_execution_backend.DockerExecutionBackend.submit",
                       "optpilot.candidate_runtime.CandidateDockerBackend._connect",
                       "optpilot.candidate_runtime.CandidateDockerBackend.submit",
                       "optpilot.procedure_runtime.LocalProcedureBackend.submit"):
            context = patch(target, side_effect=AssertionError("native or authored execution attempted"))
            context.start()
            self.addCleanup(context.stop)
        self.arguments = {"role": "owner", "run_id": "owner-run", "evaluation_ref": self.fixture.owner["evaluation_ref"],
            "runtime": deepcopy(self.fixture.runtime), "environment": "main", "group_state_dir": self.state,
            "provider_state_dir": self.root / "owner-providers", "deployment": {"initializationSchema": True,
                "functions": {"imageId": "sha256:" + "a" * 64, "dockerCommand": sys.executable,
                              "timeoutSeconds": 30, "maxOutputBytes": 4096}}}

    def review(self, **overrides):
        return providers.inspect_shared_member_deployment(self.store, **{**self.arguments, **overrides})

    def resolve(self, review, **overrides):
        return providers.resolve_shared_member_deployment(self.store, expected_review_id=review["review_id"],
                                                         **{**self.arguments, **overrides})

    def register_owner(self):
        review = self.review()
        self.assertTrue(review["ready"], review["readiness"])
        member = deepcopy(self.fixture.owner)
        member.update(providers=review["providers"], review=review)
        self.fixture.owner, self.fixture.host = member, review["host_binding"]
        shared.create_local_shared_registration(self.store, state_dir=self.state, group_id=self.fixture.group_id,
                                               owner=member, host_binding=review["host_binding"])
        return review

    def peer_arguments(self):
        self.fixture.open_fixture()
        return {**self.arguments, "role": "peer", "run_id": "peer-run",
            "evaluation_ref": self.fixture.peer["evaluation_ref"], "provider_state_dir": self.root / "peer-providers",
            "owner_host_binding": self.fixture.host, "system_binding": self.fixture.system_facts}

    def register_peer(self):
        arguments = self.peer_arguments()
        review = providers.inspect_shared_member_deployment(self.store, **arguments)
        self.assertTrue(review["ready"], review["readiness"])
        member = deepcopy(self.fixture.peer)
        member.update(providers=review["providers"], review=review)
        shared.prepare_local_shared_member(self.store, state_dir=self.state, group_id=self.fixture.group_id, member=member)
        status = shared.local_shared_registration_status(self.store, state_dir=self.state, group_id=self.fixture.group_id)
        shared.commit_local_shared_member(self.store, state_dir=self.state, group_id=self.fixture.group_id,
                                         expected_member_id=status["peer"]["member_id"])
        return review, arguments

    def test_owner_review_freezes_real_builtin_providers_without_allocation_or_launch(self):
        before = self.fixture.counts()
        original = deepcopy(self.arguments["runtime"])
        review = self.review()
        self.assertTrue(review["ready"], review["readiness"])
        self.assertIsNone(review["providers"]["candidate"])
        self.assertEqual(review["host_binding"]["resolution"]["configuration"],
                         {"run_id": "owner-run", "environment_version": self.fixture.owner_env})
        self.assertEqual(self.arguments["runtime"], original)
        self.assertEqual(self.fixture.counts(), before)
        self.assertFalse(self.state.exists())
        self.assertEqual(review["providers"]["functions"]["config"]["state_dir"], str(self.root / "owner-providers/functions"))
        self.assertEqual(review["inputs"]["provider_state_dir"], str(self.root / "owner-providers"))
        self.assertEqual(providers.validate_review(review), review)

    def test_exact_resolve_returns_original_real_provider_identities(self):
        review = self.review()
        current, (candidate, functions, procedure) = self.resolve(review)
        self.assertIsNone(candidate)
        self.assertIsInstance(functions, DockerExecutionBackend)
        self.assertIsInstance(procedure, LocalProcedureBackend)
        self.assertEqual(current["review_id"], review["review_id"])
        self.assertEqual(current["descriptions"], review["descriptions"])

    def test_changed_caps_state_path_host_source_and_readiness_cannot_recover(self):
        review = self.review()
        deployment = deepcopy(self.arguments["deployment"])
        deployment["functions"]["timeoutSeconds"] = 31
        with self.assertRaisesRegex(ValueError, "original successful review"):
            self.resolve(review, deployment=deployment)
        with self.assertRaisesRegex(ValueError, "original successful review"):
            self.resolve(review, provider_state_dir=self.root / "other-providers")
        with patch.object(DockerExecutionBackend, "prepare", return_value={"ready": False}):
            self.assertFalse(self.review()["ready"])
            with self.assertRaisesRegex(ValueError, "original successful review"):
                self.resolve(review)
        original = providers._resolve
        def changed(inputs, **kwargs):
            bindings, resolved, evaluation = original(inputs, **kwargs)
            bindings["host_binding"]["resolution"]["interpreter"]["sha256"] = "e" * 64
            return bindings, resolved, evaluation
        with patch.object(providers, "_resolve", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "original successful review"):
                self.resolve(review)

    def test_static_scope_failure_stops_before_provider_construction(self):
        with patch.object(providers, "_resolve", side_effect=AssertionError("provider resolved")):
            result = self.review(role="peer")
            self.assertFalse(result["ready"])
            self.assertIsNone(result["readiness"])

    def test_provider_root_must_be_outside_group_and_ledger(self):
        for target in (self.state, self.state / "providers", self.root, self.store / "providers"):
            with self.subTest(target=target):
                review = self.review(provider_state_dir=target)
                self.assertFalse(review["ready"])
                self.assertIsNone(review["review_id"])

    def test_ledger_sidecar_symlink_rejected_before_provider_resolution(self):
        target = self.root / "foreign-sidecar"
        target.write_bytes(b"foreign")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = self.store / ("experiments.sqlite3" + suffix)
            self.assertFalse(sidecar.exists())
            sidecar.symlink_to(target)
            try:
                with self.subTest(suffix=suffix), \
                        patch.object(providers, "_inspect", side_effect=AssertionError("provider review attempted")):
                    with self.assertRaises(ValueError):
                        self.review()
            finally:
                sidecar.unlink()
        self.assertEqual(target.read_bytes(), b"foreign")

    def test_peer_review_uses_actual_registered_owner_and_confirmed_system(self):
        owner = self.register_owner()
        peer, _ = self.register_peer()
        self.assertEqual(peer["host_binding"], owner["host_binding"])
        self.assertEqual(peer["system_binding"], self.fixture.system_facts)
        self.assertNotEqual(peer["providers"]["functions"]["config"]["state_dir"], owner["providers"]["functions"]["config"]["state_dir"])
        self.assertEqual(self.fixture.counts()[0], 1)
        self.assertEqual(self.fixture.counts()[2], 0)

    def test_peer_cannot_adopt_caller_system_provider_or_host(self):
        self.register_owner()
        arguments = self.peer_arguments()
        for key in ("provider_id", "system_id", "open_journal_id"):
            changed = deepcopy(arguments)
            changed["system_binding"][key] = "foreign"
            with self.subTest(key=key):
                review = providers.inspect_shared_member_deployment(self.store, **changed)
                self.assertFalse(review["ready"])
        changed = deepcopy(arguments)
        changed["owner_host_binding"]["coordinator_id"] = "other"
        self.assertFalse(providers.inspect_shared_member_deployment(self.store, **changed)["ready"])

    def test_committed_peer_recovery_allows_pending_close_but_new_review_does_not(self):
        self.register_owner()
        review, arguments = self.register_peer()
        self.fixture.close_intent()
        self.assertFalse(providers.inspect_shared_member_deployment(self.store, **arguments)["ready"])
        group = local._read_json(self.state / "group.json")
        intent = local._read_json(self.state / "peer.json")
        current, _ = providers.resolve_registered_shared_member(group, intent)
        self.assertEqual(current["review_id"], review["review_id"])

    def test_uncommitted_or_modified_member_cannot_use_recovery_resolver(self):
        self.register_owner()
        _, _ = self.register_peer()
        group = local._read_json(self.state / "group.json")
        intent = local._read_json(self.state / "peer.json")
        (self.state / "peer.json").unlink()
        with self.assertRaises(ValueError):
            providers.resolve_registered_shared_member(group, intent)

    def test_terminated_owner_cannot_be_reconstructed_for_active_peer(self):
        self.register_owner()
        self.register_peer()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_connections SET termination_confirmed_at=10")
        with self.assertRaisesRegex(ValueError, "original successful review"):
            providers.resolve_registered_shared_member(local._read_json(self.state / "group.json"),
                                                       local._read_json(self.state / "peer.json"))

    def test_registration_checks_review_identity_and_provider_descriptions(self):
        self.register_owner()
        group = local._read_json(self.state / "group.json")
        changed = deepcopy(group["owner"])
        changed["review"]["descriptions"]["functions"]["backend_id"] = "forged"
        with self.assertRaisesRegex(ValueError, "successful review"):
            with read_database(self.store) as db:
                storage.fixed_member(db, changed, role="owner", directory=self.state)

    def program_arguments(self):
        from _interaction_real_fixture import build_interactive_job_shop

        candidate = CandidateDockerBackend(self.root / "fixed-program-candidate", resource_store=self.store,
            image_id="sha256:" + "a" * 64, docker_command=sys.executable, timeout_seconds=60,
            max_line_bytes=1048576, max_stderr_bytes=65536, max_messages=10000, max_journal_bytes=67108864)
        fixture = build_interactive_job_shop(self.store, candidate_backend_binding=candidate.binding)
        return {**self.arguments, "evaluation_ref": fixture["refs"]["evaluation"], "runtime": fixture["runtime"],
            "environment": "factory", "deployment": {"initializationSchema": fixture["initialization_schema"],
                "functions": self.arguments["deployment"]["functions"], "candidate": {
                    "imageId": "sha256:" + "a" * 64, "dockerCommand": sys.executable, "timeoutSeconds": 60,
                    "maxLineBytes": 1048576, "maxStderrBytes": 65536, "maxMessages": 10000, "maxJournalBytes": 67108864}}}

    def test_real_program_candidate_preserves_exact_runtime_directory_and_identity(self):
        arguments = self.program_arguments()
        runtime = deepcopy(arguments["runtime"])
        review = providers.inspect_shared_member_deployment(self.store, **arguments)
        self.assertTrue(review["ready"], review["readiness"])
        self.assertEqual(review["providers"]["candidate"], runtime["spec"]["backends"]["candidate"])
        self.assertEqual(arguments["runtime"], runtime)
        current, resolved = providers.resolve_shared_member_deployment(self.store,
            expected_review_id=review["review_id"], **arguments)
        self.assertIsInstance(resolved[0], CandidateDockerBackend)
        self.assertEqual(current["descriptions"], review["descriptions"])
        self.assertEqual(self.fixture.counts()[0], 0)
        self.assertEqual(self.fixture.counts()[2], 0)

    def test_candidate_caps_and_native_read_modes_require_exact_runtime(self):
        arguments = self.program_arguments()
        for change in ({"maxMessages": 9999}, {"nativeEngineReads": True}, {"meterExecutionCount": True}):
            altered = deepcopy(arguments)
            altered["deployment"]["candidate"].update(change)
            with self.subTest(change=change):
                self.assertFalse(providers.inspect_shared_member_deployment(self.store, **altered)["ready"])

    def test_peer_provider_overlap_rejected_before_provider_construction(self):
        self.register_owner()
        arguments = self.peer_arguments()
        arguments["provider_state_dir"] = self.root / "owner-providers"
        with patch.object(providers, "_candidate_provider", side_effect=AssertionError("candidate constructed")), \
                patch("optpilot.docker_execution_backend.DockerExecutionBackend.__init__", side_effect=AssertionError("functions constructed")):
            self.assertFalse(providers.inspect_shared_member_deployment(self.store, **arguments)["ready"])


if __name__ == "__main__":
    unittest.main()
