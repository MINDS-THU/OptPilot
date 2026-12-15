"""Local simulation-only budget admission with explicit in-memory providers.

No Docker, authored process or socket is used. The real local controller,
runner admission, provider freezing and execution ledger remain in use.
"""

from copy import deepcopy
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_batch_support as fixture
from optpilot import local_evaluation as local
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER as COUNT
from optpilot._experiment_store import read_database
from optpilot.definition_store import read_definition
from optpilot.evaluation_ledger import read_evaluation
from optpilot.evaluation_preflight import preflight_evaluation


class MemoryProvider:
    def __init__(self, identity, binding, *, metered=False):
        self.identity, self.fixed = identity, deepcopy(binding)
        self.metered, self.reject_limited = metered, False
        self.preparations, self.submissions = [], {}

    def binding(self, store):
        return deepcopy(self.fixed)

    def describe(self):
        return {"backend_id": self.identity, "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {},
                "meters": {COUNT: {"unit": "executions", "enforcement": ["admission", "hard"]}}
                          if self.metered else {}}

    def prepare(self, value, limits):
        self.preparations.append(deepcopy(limits))
        ready = not (limits and self.reject_limited)
        result = {"ready": ready, "issues": [] if ready else ["limited preparation rejected"],
                  "versions": [], "estimates": {COUNT: 1} if self.metered else {}}
        if ready:
            result["request"] = {"input": deepcopy(value), "limits": deepcopy(limits)}
        return result

    def submit(self, submission, request):
        previous = self.submissions.setdefault(submission, deepcopy(request))
        if previous != request:
            raise AssertionError("Original submission changed")
        return self.inspect(submission)

    def inspect(self, submission, backend_execution_id=None):
        if submission not in self.submissions:
            raise AssertionError("Unknown in-memory submission")
        return {"status": "running", "uncertainty": False, "native": {"in_memory": True},
                "backend_execution_id": "memory:" + submission}

    def results(self, backend_execution_id):
        return {"status": "pending", "usage": [], "issues": []}

    def budget_usage(self, submission, backend_execution_id=None):
        return None


class MemoryHost:
    """Replace only the batch host's process/socket boundary."""
    opened = []

    def __init__(self, store, environment_version, *, deployment, broker_factory, **kwargs):
        self.provider_id = "memory-host"
        self.deployment, self.environment_version = deployment, environment_version
        self.broker_factory = broker_factory

    def attach(self):
        self.opened.append(self)
        self.broker = self.broker_factory(self.provider_id, self.deployment)
        return SimpleNamespace(environment_version=self.environment_version,
            binding={"provider_id": self.provider_id, "deployment": self.deployment})

    def close(self):
        pass


@unittest.skipUnless(os.name == "posix", "local batch controller requires POSIX")
class LocalBatchBudgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.BatchSupportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.state = self.store.parent / "count-local-controller"
        self.runtime = deepcopy(self.fixture.runtime)
        program = deepcopy(self.fixture.f.fixture.program)
        program["command"] = [sys.executable, "-m", "optpilot.docker_execution_backend"]
        self.binding = {"adapter": program, "credentials": {}, "config": {
            "state_dir": str(self.store.parent / "simulation"), "resource_store": str(self.store),
            "image_id": "sha256:" + "1" * 64, "docker_command": sys.executable,
            "timeout_seconds": 10, "max_output_bytes": 1024, "meter_execution_count": True}}
        self.environment = deepcopy(read_definition(self.store,
            self.fixture.evaluation["spec"]["environments"][""])["document"])
        self.environment["spec"].update(config={"backend": "simulation"}, backends={"simulation": self.binding})
        self.evaluation = deepcopy(self.fixture.evaluation)
        self.evaluation["spec"]["budget"]["limits"] = [
            {"meter": COUNT, "limit": 2, "enforcement": "hard"},
            {"meter": COUNT, "limit": 1, "participant": "participant", "enforcement": "admission"}]
        self.ref = self.save_evaluation()
        generic = {"adapter": self.fixture.f.fixture.program, "config": None, "credentials": {}}
        self.providers = (MemoryProvider("memory-simulation", self.binding, metered=True),
                          MemoryProvider("memory-functions", generic), MemoryProvider("memory-procedure", generic))
        self.deployment = {"initializationSchema": True, "functions": {
            "imageId": self.binding["config"]["image_id"], "dockerCommand": sys.executable,
            "timeoutSeconds": 10, "maxOutputBytes": 1024}}
        self.args = {"evaluation_ref": self.ref, "runtime": self.runtime, "profile": "batch",
                     "environment": "", "deployment": self.deployment, "state_dir": self.state}
        self.resolver = patch.object(local, "_providers", side_effect=self.resolve)
        self.resolve_mock = self.resolver.start()
        self.addCleanup(self.resolver.stop)
        MemoryHost.opened = []

    def save_evaluation(self):
        self.evaluation["spec"]["environments"] = {"": self.fixture.save(self.environment)}
        return self.fixture.save(self.evaluation)

    def resolve(self, *args):
        names = ("simulation", "functions", "procedure")
        bindings = {name: provider.binding(self.store) for name, provider in zip(names, self.providers)}
        bindings["descriptions"] = {name: provider.describe() for name, provider in zip(names, self.providers)}
        return bindings, self.providers, deepcopy(self.evaluation)

    def review(self, **overrides):
        return local.inspect_local_deployment(self.store, **{**self.args, **overrides})

    def prepare(self):
        review = self.review()
        self.assertTrue(review["ready"], review)
        return local.prepare_local_evaluation(self.store, **self.args, run_id="local-budget",
            expected_deployment_id=review["deployment_id"])

    def test_static_eligibility_is_read_only_and_does_not_resolve_providers(self):
        before = (self.store / "experiments.sqlite3").read_bytes()
        with patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                patch("socket.socket", side_effect=AssertionError("socket opened")):
            for environment in (None, ""):
                result = preflight_evaluation(self.store, self.ref, self.runtime, profile="batch", environment=environment)
                self.assertTrue(result["validation"]["valid"], result)
                self.assertTrue(result["support"]["valid"], result)
        self.resolve_mock.assert_not_called()
        self.assertEqual((self.store / "experiments.sqlite3").read_bytes(), before)

    def test_static_scope_rejects_disabled_foreign_and_unsupported_fixed_config(self):
        original = deepcopy(self.binding)
        variants = []
        for value in (False, 1, "true", None):
            changed = deepcopy(original)
            changed["config"]["meter_execution_count"] = value
            variants.append(changed)
        changed = deepcopy(original)
        changed["adapter"]["command"] = ["foreign-backend"]
        variants.append(changed)
        changed = deepcopy(original)
        changed["config"]["hard_wall_time"] = True
        variants.append(changed)
        changed = deepcopy(original)
        del changed["config"]["state_dir"]
        variants.append(changed)
        for changed in variants:
            with self.subTest(binding=changed):
                self.environment["spec"]["backends"]["simulation"] = changed
                review = self.review(evaluation_ref=self.save_evaluation())
                self.assertTrue(review["validation"]["valid"], review)
                self.assertFalse(review["support"]["valid"], review)
                self.assertIsNone(review["readiness"])
        self.resolve_mock.assert_not_called()

    def test_runtime_overrides_and_other_budget_meters_still_rejected(self):
        runtime = deepcopy(self.runtime)
        runtime["spec"]["backends"]["tool"] = self.binding
        self.assertFalse(self.review(runtime=runtime)["support"]["valid"])
        for meter in ("wall_time_seconds", "trial_count", "foreign_count"):
            with self.subTest(meter=meter):
                self.evaluation["spec"]["budget"]["limits"] = [{"meter": meter, "limit": 2, "enforcement": "hard"}]
                review = self.review(evaluation_ref=self.save_evaluation())
                self.assertFalse(review["support"]["valid"], review)
        self.resolve_mock.assert_not_called()

    def test_static_scope_rejects_non_backend_environment_config_without_throwing(self):
        for config in (None, [], {}, {"backend": []}, {"backend": {}}, {"backend": "missing"}):
            with self.subTest(config=config):
                self.environment["spec"]["config"] = config
                review = self.review(evaluation_ref=self.save_evaluation())
                self.assertTrue(review["validation"]["valid"], review)
                self.assertFalse(review["support"]["valid"], review)
        self.resolve_mock.assert_not_called()

    def test_review_confirms_each_mode_with_one_execution_without_allocating(self):
        with read_database(self.store) as db:
            before = db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0]
        with patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                patch("socket.socket", side_effect=AssertionError("socket opened")):
            review = self.review()
        self.assertTrue(review["ready"], review)
        self.assertEqual(self.providers[0].preparations, [[], [
            {"meter": COUNT, "enforcement": "admission", "limit": 1},
            {"meter": COUNT, "enforcement": "hard", "limit": 1}]])
        self.assertEqual(self.providers[1].preparations, [[]])
        self.assertFalse(any(provider.submissions for provider in self.providers))
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], before)
        self.assertFalse((self.state / "launch.json").exists())

    def test_review_rejects_uncovered_count_paths_and_missing_final_metering(self):
        for index in (0, 1, 2):
            with self.subTest(provider=index):
                provider = self.providers[index]
                if index == 0:
                    provider.budget_usage = None
                else:
                    provider.metered = True
                review = self.review()
                self.assertFalse(review["ready"], review)
                self.assertIn("simulation-only", review["readiness"]["errors"][0]["message"])
                self.assertFalse(any(provider.submissions for provider in self.providers))
                if index == 0:
                    del provider.budget_usage
                else:
                    provider.metered = False

    def test_limited_prepare_rejection_cannot_allocate(self):
        self.providers[0].reject_limited = True
        review = self.review()
        self.assertFalse(review["ready"], review)
        self.assertIn("rejected execution-count preparation", review["readiness"]["errors"][0]["message"])
        with self.assertRaisesRegex(ValueError, "not ready"):
            local.prepare_local_evaluation(self.store, **self.args, run_id="local-budget",
                expected_deployment_id=review["deployment_id"])
        self.assertFalse((self.state / "launch.json").exists())

    def test_review_approval_cannot_enable_function_count_before_prepare(self):
        review = self.review()
        self.providers[1].metered = True
        with self.assertRaisesRegex(ValueError, "not ready"):
            local.prepare_local_evaluation(self.store, **self.args, run_id="local-budget",
                expected_deployment_id=review["deployment_id"])
        self.assertFalse((self.state / "launch.json").exists())

    def test_builtin_provider_review_checks_exact_count_binding_before_creation(self):
        from optpilot.docker_execution_backend import DockerExecutionBackend

        # The static gate is only eligibility: this fixture names the builtin
        # command but intentionally has foreign source. Exact review must fail
        # before either a native contact or a provider journal is created.
        self.resolver.stop()
        with patch.object(DockerExecutionBackend, "__init__", side_effect=AssertionError("provider created")), \
                patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                patch("socket.socket", side_effect=AssertionError("socket opened")):
            review = self.review()
        self.assertTrue(review["support"]["valid"], review)
        self.assertFalse(review["ready"], review)
        self.assertIn("exact Core Docker", review["readiness"]["errors"][0]["message"])
        self.assertFalse((self.store.parent / "simulation").exists())

    def test_local_prepare_resume_preserves_original_count_rules_and_execution(self):
        prepared = self.prepare()
        self.assertIsNone(prepared["evaluation"]["admitted_at"])
        manifest = (self.state / "launch.json").read_bytes()
        for attempt in range(2):
            polls = iter((False, True))
            with patch("optpilot._batch_runner.BatchAdapterHost", MemoryHost), \
                    patch("optpilot._batch_runner.resolve_batch_host", return_value={"in_memory": True}), \
                    patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                    patch("socket.socket", side_effect=AssertionError("socket opened")):
                status = local.resume_local_evaluation(state_dir=self.state, run_id="local-budget",
                    cancel_event=lambda: next(polls))
            self.assertIsNotNone(status["evaluation"]["admitted_at"])
            self.assertFalse(status["controller"]["active"])
            self.assertEqual((self.state / "launch.json").read_bytes(), manifest)
            resolution = read_evaluation(self.store, "local-budget")["resolution"]["batch"]
            self.assertEqual(resolution["simulation_description"], self.providers[0].describe())
            self.assertEqual(resolution["function_description"]["meters"], {})
            with read_database(self.store) as db:
                executions = list(db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=?",
                    (self.providers[2].identity,)))
            self.assertEqual(len(executions), 1)
            self.assertEqual(len(self.providers[2].submissions), 1)
        self.assertEqual(len(MemoryHost.opened), 2)
        self.assertFalse(BatchEvaluationRunner._function_budgets)

    def test_recovery_rejects_changed_description_before_host_start(self):
        self.prepare()
        self.providers[1].metered = True
        with patch("optpilot._batch_runner.BatchAdapterHost", side_effect=AssertionError("host started")):
            with self.assertRaisesRegex(ValueError, "Recovery providers differ"):
                local.resume_local_evaluation(state_dir=self.state, run_id="local-budget")
        self.assertIsNone(read_evaluation(self.store, "local-budget")["admitted_at"])

    def test_runner_rechecks_final_metering_before_allocation_or_host_start(self):
        self.prepare()
        self.providers[0].budget_usage = None
        with patch("optpilot._batch_runner.BatchAdapterHost", side_effect=AssertionError("host started")):
            with self.assertRaisesRegex(ValueError, "does not enforce this budget"):
                local.resume_local_evaluation(state_dir=self.state, run_id="local-budget")
        self.assertIsNone(read_evaluation(self.store, "local-budget")["admitted_at"])

    def enable_joint(self):
        self.providers[1].metered = True
        self.deployment["functions"]["meterExecutionCount"] = True

    def test_joint_review_prepares_both_paths_with_same_modes_without_execution(self):
        self.enable_joint()
        with patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                patch("socket.socket", side_effect=AssertionError("socket opened")):
            review = self.review()
        self.assertTrue(review["ready"], review)
        limited = [{"meter": COUNT, "enforcement": mode, "limit": 1} for mode in ("admission", "hard")]
        for provider in self.providers[:2]:
            self.assertEqual(provider.preparations, [[], limited])
            self.assertFalse(provider.submissions)
        self.assertFalse((self.state / "launch.json").exists())

    def test_joint_review_rejects_missing_capability_and_limited_function_refusal(self):
        self.enable_joint()
        functions = self.providers[1]
        for problem in ("unmetered", "no_final_usage", "wrong_unit", "missing_hard", "limited_refusal"):
            with self.subTest(problem=problem):
                original = functions.describe
                description = original()
                if problem == "wrong_unit":
                    description["meters"][COUNT]["unit"] = "seconds"
                if problem == "missing_hard":
                    description["meters"][COUNT]["enforcement"] = ["admission"]
                if problem == "unmetered":
                    description["meters"] = {}
                functions.describe = lambda: deepcopy(description)
                functions.budget_usage = None if problem == "no_final_usage" else lambda *_: None
                functions.reject_limited = problem == "limited_refusal"
                review = self.review()
                self.assertFalse(review["ready"], review)
                self.assertFalse(any(provider.submissions for provider in self.providers))
                functions.describe = original
                del functions.budget_usage
                functions.reject_limited = False

    def test_joint_static_scope_rejects_multiple_participants_empty_budget_and_extra_backends(self):
        self.enable_joint()
        original = deepcopy(self.evaluation)
        for problem in ("multiple_participants", "empty_budget", "extra_backend"):
            with self.subTest(problem=problem):
                self.evaluation = deepcopy(original)
                if problem == "multiple_participants":
                    self.evaluation["spec"]["participants"]["peer"] = next(iter(self.evaluation["spec"]["participants"].values()))
                elif problem == "empty_budget":
                    self.evaluation["spec"]["budget"]["limits"] = []
                else:
                    self.environment["spec"]["backends"]["unused"] = self.binding
                review = self.review(evaluation_ref=self.save_evaluation())
                self.assertFalse(review["support"]["valid"], review)
                self.assertIsNone(review["readiness"])
        self.resolve_mock.assert_not_called()

    def test_joint_resume_preserves_provider_identity_and_reconciles_completed_function_usage(self):
        self.enable_joint()
        self.prepare()
        manifest = (self.state / "launch.json").read_bytes()
        for _ in range(2):
            with patch("optpilot._batch_runner.BatchAdapterHost", MemoryHost), \
                    patch("optpilot._batch_runner.resolve_batch_host", return_value={"in_memory": True}), \
                    patch("subprocess.Popen", side_effect=AssertionError("process started")), \
                    patch("socket.socket", side_effect=AssertionError("socket opened")):
                runner = BatchEvaluationRunner(self.store, self.ref, self.runtime, state_dir=self.state / "runtime",
                    simulation_backend=self.providers[0], function_backend=self.providers[1], procedure_backend=self.providers[2],
                    initialization_schema=True, environment="", run_id="local-budget")
                self.assertTrue(runner._function_budgets)
                with patch.object(runner.gateway, "pump"), patch.object(runner.handlers, "tick"), \
                        patch.object(runner, "_reports"), patch.object(runner._batch_broker, "reconcile_budget") as simulation, \
                        patch("optpilot._batch_runner.reconcile_function_budgets") as functions:
                    runner.step()
                simulation.assert_called_once_with("local-budget")
                functions.assert_called_once_with(self.store, "local-budget", self.providers[1])
                runner.host.close()
        self.assertEqual((self.state / "launch.json").read_bytes(), manifest)
        self.assertEqual(len(self.providers[2].submissions), 1)
        self.assertEqual(read_evaluation(self.store, "local-budget")["resolution"]["batch"]["function_description"],
                         self.providers[1].describe())
        self.providers[1].metered = False
        with patch("optpilot._batch_runner.BatchAdapterHost", side_effect=AssertionError("host started")):
            with self.assertRaisesRegex(ValueError, "Recovery providers"):
                BatchEvaluationRunner(self.store, self.ref, self.runtime, state_dir=self.state / "runtime",
                    simulation_backend=self.providers[0], function_backend=self.providers[1], procedure_backend=self.providers[2],
                    initialization_schema=True, environment="", run_id="local-budget")


if __name__ == "__main__":
    unittest.main()
