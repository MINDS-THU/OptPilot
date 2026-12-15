"""Local controller boundaries: original identity, no review effects, uncertainty."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import test_batch_support as fixture
from optpilot import local_evaluation as local
from optpilot._experiment_store import read_database
from optpilot.evaluation_ledger import admit_evaluation, read_evaluation


@unittest.skipUnless(os.name == "posix", "local controller requires POSIX")
class LocalEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.BatchSupportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        with read_database(self.store) as db:
            self.initial_runs = db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0]
        self.ref = self.fixture.save(self.fixture.evaluation)
        self.state = self.store.parent / "local-controller"
        self.runtime = deepcopy(self.fixture.runtime)
        self.deployment = {"initializationSchema": True, "functions": {
            "imageId": "sha256:" + "1" * 64, "dockerCommand": sys.executable,
            "timeoutSeconds": 10, "maxOutputBytes": 1024}}
        self.providers = tuple(Mock() for _ in range(3))
        for provider in self.providers:
            provider.prepare.return_value = {"ready": True}
        self.bindings = {"test": "original-fixed-provider"}
        self.resolver = patch.object(local, "_providers", return_value=(
            self.bindings, self.providers, deepcopy(self.fixture.evaluation)))
        self.resolve = self.resolver.start()
        self.addCleanup(self.resolver.stop)
        self.args = {"evaluation_ref": self.ref, "runtime": self.runtime, "profile": "batch",
                     "environment": "", "deployment": self.deployment, "state_dir": self.state}

    def review(self, **overrides):
        return local.inspect_local_deployment(self.store, **{**self.args, **overrides})

    def prepare(self, **overrides):
        review = self.review()
        self.assertTrue(review["ready"], review)
        return local.prepare_local_evaluation(self.store, **{**self.args, "run_id": "original",
            "expected_deployment_id": review["deployment_id"], **overrides})

    def status(self):
        return local.local_evaluation_status(state_dir=self.state, run_id="original")

    def test_review_prepares_only_and_never_allocates_or_executes_authored_code(self):
        original = deepcopy(self.runtime)
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected authored process")):
            review = self.review()
        self.assertTrue(review["ready"])
        self.assertEqual(review["environment"], "")
        self.assertEqual(self.runtime, original)
        for provider in self.providers:
            provider.submit.assert_not_called()
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], self.initial_runs)
        self.assertFalse((self.state / "launch.json").exists())

    def test_invalid_input_and_unsupported_profile_do_not_resolve_providers(self):
        for overrides in ({"runtime": []}, {"profile": "interaction"}, {"profile": "unknown"}):
            with self.subTest(overrides=overrides):
                self.resolve.reset_mock()
                self.assertFalse(self.review(**overrides)["ready"])
                self.resolve.assert_not_called()

    def test_review_bounds_each_validation_result_and_preserves_failure(self):
        issues = [{"path": "$." + "p" * 5000, "message": "m" * 5000, "schema_path": "s" * 5000}
                  for _ in range(150)]
        for invalid in ("validation", "support"):
            with self.subTest(invalid=invalid):
                static = {"validation": {"valid": True, "errors": []}, "support": {"valid": True, "errors": []}}
                static[invalid] = {"valid": False, "errors": issues}
                with patch.object(local, "preflight_evaluation", return_value=static):
                    result = self.review()
                self.assertFalse(result["ready"])
                self.assertFalse(result[invalid]["valid"])
                self.assertEqual(len(result[invalid]["errors"]), 100)
                self.assertTrue(all(len(value) <= 1024 for issue in result[invalid]["errors"] for value in issue.values()))
                self.assertIn("omitted", result[invalid]["errors"][-1]["message"])
                self.resolve.assert_not_called()

    def test_unsupported_runtime_override_is_not_silently_discarded(self):
        runtime = deepcopy(self.runtime)
        runtime["spec"]["backends"]["unused"] = {"adapter": self.fixture.f.fixture.program,
                                                        "config": None, "credentials": {}}
        review = self.review(runtime=runtime)
        self.assertTrue(review["validation"]["valid"])
        self.assertFalse(review["support"]["valid"])
        self.resolve.assert_not_called()

    def test_readiness_failure_cannot_allocate(self):
        self.providers[0].prepare.return_value = {"ready": False}
        review = self.review()
        self.assertFalse(review["ready"])
        with self.assertRaisesRegex(ValueError, "not ready"):
            local.prepare_local_evaluation(self.store, **self.args, run_id="original",
                                           expected_deployment_id=review["deployment_id"])
        self.assertFalse((self.state / "launch.json").exists())

    def test_approval_id_binds_inputs_provider_identity_and_directory(self):
        reviewed = self.review()["deployment_id"]
        self.bindings["test"] = "changed-provider"
        with self.assertRaisesRegex(ValueError, "changed since review"):
            local.prepare_local_evaluation(self.store, **self.args, run_id="original", expected_deployment_id=reviewed)
        self.assertFalse((self.state / "launch.json").exists())
        self.assertNotEqual(self.review(state_dir=self.state.parent / "other")["deployment_id"], reviewed)

    def test_preparation_writes_manifest_before_allocation_and_retries_exactly(self):
        allocate = local.allocate_evaluation
        seen = []

        def record(*args, **kwargs):
            manifest = local._read_json(self.state / "launch.json")
            seen.append(manifest["run_id"])
            return allocate(*args, **kwargs)

        with patch.object(local, "allocate_evaluation", side_effect=record):
            first = self.prepare()
        manifest = (self.state / "launch.json").read_bytes()
        second = self.prepare()
        self.assertEqual(first, second)
        self.assertEqual(seen, ["original"])
        self.assertEqual((self.state / "launch.json").read_bytes(), manifest)
        self.assertIsNone(first["evaluation"]["admitted_at"])
        with self.assertRaisesRegex(ValueError, "Recovery inputs differ"):
            self.prepare(deployment={**self.deployment, "initializationSchema": False})
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], self.initial_runs + 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_crash_after_manifest_before_allocation_recovers_original_id(self):
        with patch.object(local, "allocate_evaluation", side_effect=RuntimeError("allocation interruption")):
            with self.assertRaisesRegex(RuntimeError, "allocation interruption"):
                self.prepare()
        self.assertIsNone(self.status()["evaluation"])
        resumed = local.resume_local_evaluation(state_dir=self.state, run_id="original", cancel_event=lambda: True)
        self.assertIsNotNone(resumed["evaluation"]["allocated_at"])
        self.assertFalse(resumed["controller"]["active"])
        self.assertIsNone(resumed["cancel"]["requested_at"])

    def test_one_run_cannot_be_prepared_in_another_directory_before_admission(self):
        self.prepare()
        other = self.state.parent / "second-controller"
        review = self.review(state_dir=other)
        with self.assertRaisesRegex(ValueError, "owned by another local deployment"):
            local.prepare_local_evaluation(self.store, **{**self.args, "state_dir": other}, run_id="original",
                expected_deployment_id=review["deployment_id"])
        self.assertFalse((other / "launch.json").exists())
        self.assertIsNone(self.status()["evaluation"]["admitted_at"])

    def test_ownership_before_manifest_crash_can_only_retry_original_directory(self):
        write = local._write_json

        def interrupted(directory, name, value, **kwargs):
            if name == "launch.json":
                raise RuntimeError("manifest interruption")
            return write(directory, name, value, **kwargs)

        with patch.object(local, "_write_json", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "manifest interruption"):
                self.prepare()
        self.assertFalse((self.state / "launch.json").exists())
        other = self.state.parent / "other-after-crash"
        review = self.review(state_dir=other)
        with self.assertRaisesRegex(ValueError, "owned by another local deployment"):
            local.prepare_local_evaluation(self.store, **{**self.args, "state_dir": other}, run_id="original",
                expected_deployment_id=review["deployment_id"])
        self.assertIsNotNone(self.prepare()["evaluation"]["allocated_at"])

    def test_existing_nonlocal_run_cannot_be_claimed(self):
        local.allocate_evaluation(self.store, self.ref, self.runtime, run_id="original")
        with self.assertRaisesRegex(ValueError, "already exists without local ownership"):
            self.prepare()
        self.assertFalse((self.state / "launch.json").exists())

    def test_two_processes_cannot_claim_same_run_with_different_directories(self):
        children = []
        pipes = []
        gate_read, gate_write = os.pipe()
        for index in range(2):
            directory = self.state.parent / f"concurrent-{index}"
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read_fd)
                os.close(gate_write)
                try:
                    os.read(gate_read, 1)
                    os.close(gate_read)
                    review = self.review(state_dir=directory)
                    local.prepare_local_evaluation(self.store, **{**self.args, "state_dir": directory}, run_id="original",
                        expected_deployment_id=review["deployment_id"])
                    message = "prepared"
                except Exception as error:
                    message = str(error)
                os.write(write_fd, message.encode())
                os.close(write_fd)
                os._exit(0)
            os.close(write_fd)
            children.append(pid)
            pipes.append(read_fd)
        os.close(gate_read)
        os.write(gate_write, b"xx")
        os.close(gate_write)
        results = []
        for pid, descriptor in zip(children, pipes):
            _, status = os.waitpid(pid, 0)
            self.assertEqual(status, 0)
            results.append(os.read(descriptor, 8192).decode())
            os.close(descriptor)
        self.assertEqual(results.count("prepared"), 1, results)
        self.assertTrue(any("owned by another local deployment" in result for result in results), results)
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs WHERE id='original'").fetchone()[0], 1)

    def test_missing_owner_is_not_silently_recreated_on_retry_or_resume(self):
        self.prepare()
        manifest = local._read_json(self.state / "launch.json")
        (local._owner_directory(manifest) / "owner.json").unlink()
        for operation in (lambda: self.prepare(), lambda: self.status(),
                          lambda: local.resume_local_evaluation(state_dir=self.state, run_id="original")):
            with self.assertRaisesRegex(ValueError, "ownership is missing"):
                operation()

    def test_corrupt_private_status_cannot_expand_returned_fields(self):
        self.prepare()
        local._write_json(self.state, "controller.json", {"last_error": "x" * 5000})
        with self.assertRaisesRegex(ValueError, "bounded fields"):
            self.status()

    def test_changed_provider_never_starts_and_remains_recoverable(self):
        self.prepare()
        self.bindings["test"] = "different-provider"
        with patch("optpilot._batch_runner.BatchEvaluationRunner") as runner:
            with self.assertRaisesRegex(ValueError, "Recovery providers differ"):
                local.resume_local_evaluation(state_dir=self.state, run_id="original")
            runner.assert_not_called()
        status = self.status()
        self.assertFalse(status["controller"]["active"])
        self.assertIn("Recovery providers", status["controller"]["last_error"])
        self.assertIsNone(status["evaluation"]["launch_rejected_at"])

    def test_cancel_before_first_effect_is_durable_idempotent_and_rejected_without_runner(self):
        self.prepare()
        first = local.request_local_evaluation_cancel(state_dir=self.state, run_id="original")
        second = local.request_local_evaluation_cancel(state_dir=self.state, run_id="original")
        self.assertEqual(first, second)
        self.assertTrue(first["accepted"])
        self.assertIsNone(first["cancel"]["settled_at"])
        with patch("optpilot._batch_runner.BatchEvaluationRunner") as runner:
            status = local.resume_local_evaluation(state_dir=self.state, run_id="original")
            runner.assert_not_called()
        self.assertIsNotNone(status["evaluation"]["launch_rejected_at"])
        self.assertIsNotNone(status["cancel"]["settled_at"])
        self.assertIsNone(status["procedure"])
        self.assertFalse(local.request_local_evaluation_cancel(state_dir=self.state, run_id="original")["accepted"])

    def test_unknown_startup_with_pending_cancel_is_never_rewritten_as_rejection(self):
        self.prepare()
        local._write_json(self.state, "startup.json", {"run_id": "original", "started_at": local._now()})
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="original")
        with patch("optpilot._batch_runner.BatchEvaluationRunner", side_effect=OSError("provider unavailable")):
            with self.assertRaisesRegex(OSError, "provider unavailable"):
                local.resume_local_evaluation(state_dir=self.state, run_id="original")
        self.assertIsNone(self.status()["evaluation"]["launch_rejected_at"])
        self.assertIsNone(self.status()["cancel"]["settled_at"])

    def test_cancel_unknown_backend_retries_without_settling_until_sealed(self):
        self.prepare()
        admit_evaluation(self.store, "original", resolution={})
        local.request_local_evaluation_cancel(state_dir=self.state, run_id="original")
        runner = Mock(procedure_execution_id="original-execution")
        runner.step.return_value = {"run": {"sealed_at": None}}
        calls = 0

        def stopped():
            nonlocal calls
            calls += 1
            return calls > 3

        execution = {"state": {"status": "running", "uncertainty": True}, "backend_execution_id": "original-native"}
        with patch("optpilot._batch_runner.BatchEvaluationRunner", return_value=runner), \
                patch.object(local, "read_execution", return_value=execution), patch.object(local.time, "sleep"):
            status = local.resume_local_evaluation(state_dir=self.state, run_id="original", cancel_event=stopped)
        self.assertEqual(self.providers[2].cancel.call_count, 2)
        self.providers[2].cancel.assert_called_with("original-native")
        runner.close.assert_called_once()
        self.assertIsNone(status["cancel"]["settled_at"])
        self.assertIsNone(status["evaluation"]["sealed_at"])
        self.assertFalse(status["controller"]["active"])

    def test_single_controller_lock_blocks_second_driver_and_reflects_active_only(self):
        self.prepare()
        with local._controller_lock(self.state):
            self.assertTrue(self.status()["controller"]["active"])
            with self.assertRaisesRegex(ValueError, "already active"):
                local.resume_local_evaluation(state_dir=self.state, run_id="original")
        self.assertFalse(self.status()["controller"]["active"])

    def test_status_bounds_and_read_only_snapshot_preserve_original_facts(self):
        self.prepare()
        before = read_evaluation(self.store, "original")
        status = self.status()
        self.assertNotIn("runtime", status)
        self.assertNotIn("resolution", json.dumps(status))
        self.assertNotIn("report", status)
        self.assertLess(len(json.dumps(status)), 4096)
        self.assertEqual(read_evaluation(self.store, "original"), before)
        with patch.object(local, "allocate_evaluation", side_effect=AssertionError("unexpected write")):
            self.assertEqual(self.status(), status)

    def test_symbolic_link_and_foreign_run_rejected(self):
        self.prepare()
        alias = self.state.parent / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "ordinary directory"):
            local.local_evaluation_status(state_dir=alias, run_id="original")
        for operation in (local.local_evaluation_status, local.request_local_evaluation_cancel, local.resume_local_evaluation):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(ValueError, "does not own"):
                operation(state_dir=self.state, run_id="foreign")
        (self.state / "cancel.json").symlink_to(self.state / "launch.json")
        with self.assertRaises(OSError):
            self.status()

    def test_manifest_tampering_cannot_redirect_store(self):
        self.prepare()
        value = local._read_json(self.state / "launch.json")
        value["store"] = str(self.store.parent / "foreign")
        local._write_json(self.state, "launch.json", value)
        with self.assertRaisesRegex(ValueError, "identity has changed"):
            self.status()

    def test_fixed_environment_binding_checked_before_journal_or_authored_command(self):
        from optpilot.docker_execution_backend import DockerExecutionBackend
        self.resolver.stop()
        fixed = {"adapter": self.fixture.f.fixture.program, "credentials": {}, "config": {
            "state_dir": str(self.store.parent / "simulation"), "resource_store": str(self.store),
            "image_id": self.deployment["functions"]["imageId"], "docker_command": sys.executable,
            "timeout_seconds": 10, "max_output_bytes": 1024}}
        env = {"spec": {"mode": "create", "config": {"backend": "simulation"}, "backends": {"simulation": fixed}}}
        directory = local._directory(self.state, create=True)
        with patch.object(local, "_versions", return_value=("", self.fixture.evaluation, "env", env)), \
                patch.object(DockerExecutionBackend, "__init__", side_effect=AssertionError("provider journal created")), \
                patch("subprocess.Popen", side_effect=AssertionError("untrusted executable")):
            with self.assertRaisesRegex(ValueError, "exact Core Docker"):
                local._providers(self.store, directory, self.ref, "", self.deployment)
            fixed["config"]["resource_store"] = str(self.store.parent / "foreign")
            with self.assertRaisesRegex(ValueError, "another definition ledger"):
                local._providers(self.store, directory, self.ref, "", self.deployment)
        self.assertFalse((self.store.parent / "simulation").exists())

    def test_actual_provider_review_never_calls_authored_execution_entrypoints(self):
        from _batch_real_fixture import build_batch_job_shop
        from optpilot.batch_adapter_runtime import BatchAdapterHost, freeze_batch_adapter_program
        from optpilot.definition_resources import materialize_resource
        from optpilot.docker_execution_backend import DockerExecutionBackend
        from optpilot.procedure_runtime import LocalProcedureBackend

        self.resolver.stop()
        backend = DockerExecutionBackend(self.store.parent / "real-simulation", resource_store=self.store,
            image_id=self.deployment["functions"]["imageId"], docker_command=sys.executable,
            timeout_seconds=10, max_output_bytes=1024, meter_execution_count=True)
        adapter = freeze_batch_adapter_program(self.store)

        def compose(path):
            with tempfile.TemporaryDirectory() as temporary:
                source = materialize_resource(self.store, adapter["source"], Path(temporary) / "core")
                shutil.copytree(source, path, dirs_exist_ok=True)

        data = build_batch_job_shop(self.store, backend_binding=backend.binding,
            adapter_program=lambda source: {**adapter, "source": source}, compose_environment=compose,
            budget_limits=[{"meter": "docker_execution_count", "limit": 2, "enforcement": "hard"}])
        preparations = []
        prepare = DockerExecutionBackend.prepare

        def record_prepare(provider, value, limits=None):
            preparations.append((provider.config.get("meter_execution_count", False), deepcopy(limits)))
            return prepare(provider, value, limits)

        with patch.object(DockerExecutionBackend, "_connect"), \
                patch.object(DockerExecutionBackend, "prepare", record_prepare), \
                patch.object(DockerExecutionBackend, "submit", side_effect=AssertionError("container started")), \
                patch.object(LocalProcedureBackend, "submit", side_effect=AssertionError("procedure started")), \
                patch.object(BatchAdapterHost, "attach", side_effect=AssertionError("Adapter started")):
            review = self.review(evaluation_ref=data["refs"]["evaluation"], runtime=data["runtime"], environment="job_shop",
                deployment={**self.deployment, "initializationSchema": data["schemas"]["problem"]})
        self.assertTrue(review["ready"], review)
        self.assertIn((True, [{"meter": "docker_execution_count", "limit": 1, "enforcement": "hard"}]), preparations)
        self.assertEqual([limits for metered, limits in preparations if not metered], [[]])
        from optpilot.definition_store import register_definition

        single = deepcopy(data["documents"]["evaluation"])
        participant = next(iter(single["spec"]["participants"]))
        single["spec"]["participants"] = {participant: single["spec"]["participants"][participant]}
        single["spec"]["assignments"] = [item for item in single["spec"]["assignments"] if item["participant"] == participant]
        joint_ref = register_definition(self.store, single, artifact_id="joint-count-batch")["ref"]
        preparations.clear()
        with patch.object(DockerExecutionBackend, "_connect"), \
                patch.object(DockerExecutionBackend, "prepare", record_prepare), \
                patch.object(DockerExecutionBackend, "submit", side_effect=AssertionError("container started")), \
                patch.object(LocalProcedureBackend, "submit", side_effect=AssertionError("procedure started")), \
                patch.object(BatchAdapterHost, "attach", side_effect=AssertionError("Adapter started")):
            review = self.review(evaluation_ref=joint_ref, runtime=data["runtime"], environment="job_shop",
                state_dir=self.state.with_name("joint-controller"),
                deployment={**self.deployment, "initializationSchema": data["schemas"]["problem"],
                    "functions": {**self.deployment["functions"], "meterExecutionCount": True}})
        self.assertTrue(review["ready"], review)
        self.assertEqual(preparations, [(True, []), (True, [])] + [
            (True, [{"meter": "docker_execution_count", "limit": 1, "enforcement": "hard"}])] * 2)
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], self.initial_runs)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
