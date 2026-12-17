"""Simulation and Function paths share real ledger reservations; no native providers."""

from copy import deepcopy
from types import SimpleNamespace
import unittest

import test_batch_execution as batch_fixture
from test_function_runtime import BackendDouble
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER as COUNT
from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_computations import admit_computation
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import read_database
from optpilot.function_runtime import reconcile_function_budgets, resolve_function_runtime, run_computation


class CountSimulation(batch_fixture.BatchBackendDouble):
    def describe(self):
        return {**super().describe(), "meters": {COUNT: {"unit": "executions", "enforcement": ["admission", "hard"]}}}

    def prepare(self, value, limits):
        result = super().prepare(value, limits)
        result["estimates"] = {COUNT: 1}
        return result


class CountFunctions(BackendDouble):
    final_available = False

    def describe(self):
        return {**super().describe(), "meters": {COUNT: {"unit": "executions", "enforcement": ["admission", "hard"]}}}

    def prepare(self, value, limits):
        result = super().prepare(value, [])
        result["estimates"] = {COUNT: 1}
        if result["ready"]:
            result["request"]["limits"] = deepcopy(limits)
        return result

    def submit(self, submission_id, request):
        hold = find_budget_reservation(self.fixture.store, self.describe()["backend_id"], submission_id)
        assert hold["execution_id"] is not None and hold["staged_at"] is not None
        assert hold["plan"]["applied_limits"] == request["limits"]
        return super().submit(submission_id, request)

    def budget_usage(self, submission_id, backend_execution_id=None):
        if not self.final_available:
            return None
        assert submission_id in self.effects and backend_execution_id == "native:" + submission_id
        return [{"cost_id": "function-count:" + submission_id, "meter": COUNT, "amount": 1, "record_ids": []}]


class JointBatchFunctionBudgetTests(unittest.TestCase):
    def configure(self, limit):
        # Reuse the broker's authenticated call/transport fixture. Host startup
        # eligibility and recovery are covered by test_local_batch_budget.
        self.batch = batch_fixture.BatchExecutionTests()
        self.batch.backend_type = CountSimulation
        self.batch.budget = {"limits": [{"meter": COUNT, "limit": limit, "enforcement": mode}
                                      for mode in ("admission", "hard")]}
        self.batch.setUp()
        self.addCleanup(self.batch.doCleanups)
        self.store, self.run = self.batch.store, self.batch.call["evaluation_run_id"]
        self.version = self.batch.fixture.evaluation
        function = self.batch.fixture.fixture.function
        self.functions = CountFunctions(SimpleNamespace(store=self.store, function=function))

    def computation(self, identity):
        resolution = resolve_function_runtime(self.store, self.run, owner_version=self.version,
            function_pointer="/spec/permissions", input=identity, backend=self.functions)
        return admit_computation(self.store, self.run, purpose="permissions", owner_version=self.version,
            function_pointer="/spec/permissions", cause_key=identity, input=identity, resolution=resolution)

    def compute(self, value):
        return run_computation(self.store, value["computation_id"], backend=self.functions)

    def function_hold(self, value):
        return find_budget_reservation(self.store, self.functions.describe()["backend_id"], "function:" + value["computation_id"])

    def test_simulation_and_function_loss_reuse_two_holds_and_settle_only_confirmed_usage(self):
        self.configure(2)
        simulation = self.batch.backend
        simulation.response_loss = True
        with self.assertRaisesRegex(OSError, "lost submit response"):
            self.batch.broker.submit(self.batch.intent)
        batch_hold = find_budget_reservation(self.store, simulation.describe()["backend_id"], self.batch.intent["submission_id"])
        self.assertEqual(self.batch.make_broker().submit(self.batch.intent)["result"], 0)
        self.assertEqual(len(simulation.requests), 1)

        self.functions.response_loss = True
        function = self.computation("second held execution")
        with self.assertRaises(ConnectionError):
            self.compute(function)
        function_hold = self.function_hold(function)
        denied = self.compute(self.computation("over combined capacity"))
        self.assertEqual(denied["error"]["code"], "budget_admission_rejected")
        self.assertEqual(denied["attempts"], [])
        final = self.compute(function)
        self.assertIsNone(final["error"])
        self.assertEqual(final["attempts"], [function_hold["execution_id"]])
        self.assertEqual(len(self.functions.effects), 1)
        self.assertIsNone(self.function_hold(function)["closed_at"])
        self.assertIn("final metering", str(evaluation_close_blockers(self.store, self.run)))

        simulation.final_usage = [{"cost_id": "simulation-count", "meter": COUNT, "amount": 1, "record_ids": []}]
        self.functions.final_available = True
        for _ in range(2):
            self.batch.broker.reconcile_budget(self.run)
            reconcile_function_budgets(self.store, self.run, self.functions)
        self.assertEqual(usage_total(self.store, self.run, COUNT), {"amount": 2, "unit": "executions", "pending_cost_ids": []})
        self.assertEqual(find_budget_reservation(self.store, simulation.describe()["backend_id"],
            self.batch.intent["submission_id"])["execution_id"], batch_hold["execution_id"])
        self.assertEqual(self.function_hold(function)["execution_id"], function_hold["execution_id"])
        self.assertFalse(any(item["path"].startswith("budget_reservations/")
                             for item in evaluation_close_blockers(self.store, self.run)))
        denied = self.compute(self.computation("over settled capacity"))
        self.assertEqual(denied["error"]["code"], "budget_admission_rejected")
        self.assertEqual(len(self.functions.effects), 1)
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_budget_reservations WHERE evaluation_run_id=?",
                                        (self.run,)).fetchone()[0], 2)

    def test_function_consumption_denies_simulation_before_native_submission(self):
        self.configure(1)
        self.functions.final_available = True
        self.assertIsNone(self.compute(self.computation("consume first"))["error"])
        denied = self.batch.broker.submit(self.batch.intent)
        self.assertEqual(denied["status"], "rejected")
        self.assertEqual(self.batch.make_broker().submit(self.batch.intent), denied)
        self.assertEqual(self.batch.backend.submissions, [])
        self.assertEqual(usage_total(self.store, self.run, COUNT)["amount"], 1)


if __name__ == "__main__":
    unittest.main()
