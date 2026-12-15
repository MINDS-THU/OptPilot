"""Trusted FunctionRef cumulative budgets with explicit metering provider doubles."""

import base64
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_computations import admit_computation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database
from optpilot._native_docker_engine import DockerEngineStartNotDispatched
from optpilot._worker_process import ProcessOutput
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.function_runtime import reconcile_function_budgets, resolve_function_runtime, run_computation
import test_evaluation_ledger as ledger_fixture
from test_function_runtime import BackendDouble, raw_output


METER = "function_invocations"


class MeteredFunctionDouble(BackendDouble):
    def __init__(self, fixture):
        super().__init__(fixture)
        self.prepares = []
        self.rejected = False
        self.final_available = True

    def describe(self):
        return {**super().describe(), "meters": {METER: {"unit": "invocation", "enforcement": ["admission", "hard"]}}}

    def prepare(self, input, limits):
        self.prepares.append(deepcopy(limits))
        result = super().prepare(input, [])
        result["estimates"] = {METER: 1}
        if limits:
            if self.rejected:
                return {"ready": False, "issues": ["Cannot enforce original applied limit"], "versions": result["versions"],
                        "estimates": result["estimates"]}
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
        return [{"cost_id": "meter:" + submission_id, "meter": METER, "amount": 1, "record_ids": []}]


class FunctionBudgetTest(unittest.TestCase):
    def ledger(self, *, modes=("admission", "hard"), limit=1, meter=METER):
        ledger_fixture.EvaluationLedgerTest.setUp(self)
        self.document["spec"]["budget"]["limits"] = [{"meter": meter, "limit": limit, "enforcement": mode} for mode in modes]
        self.version = register_definition(self.store, self.document, artifact_id="function-budget")["ref"]
        self.run = "function-budget"
        allocate_evaluation(self.store, self.version, self.runtime, run_id=self.run, at=1)
        admit_evaluation(self.store, self.run, resolution={}, at=2)
        self.backend = MeteredFunctionDouble(self)

    def admit(self, identity):
        resolution = resolve_function_runtime(self.store, self.run, owner_version=self.version, function_pointer="/spec/permissions",
            input=identity, backend=self.backend)
        return admit_computation(self.store, self.run, purpose="permissions", owner_version=self.version,
            function_pointer="/spec/permissions", cause_key=identity, input=identity, resolution=resolution)

    def run_function(self, computation):
        return run_computation(self.store, computation["computation_id"], backend=self.backend)

    def hold(self, computation):
        return find_budget_reservation(self.store, self.backend.describe()["backend_id"], "function:" + computation["computation_id"])

    def test_loss_replays_original_staged_execution_and_late_metering_releases_only_unused_capacity(self):
        self.ledger()
        original = self.admit("first")
        self.backend.response_loss = True
        self.backend.final_available = False
        with self.assertRaises(ConnectionError):
            self.run_function(original)
        pending = self.hold(original)
        self.assertEqual(len(self.backend.effects), 1)
        self.assertIsNone(pending["closed_at"])
        self.assertEqual(pending["plan"]["applied_limits"], [{"meter": METER, "enforcement": mode, "limit": 1}
                                                           for mode in ("admission", "hard")])
        denied = self.run_function(self.admit("denied before final cost"))
        self.assertEqual(denied["error"]["code"], "budget_admission_rejected")
        self.assertEqual(denied["attempts"], [])
        final = self.run_function(original)
        self.assertEqual(final["attempts"], [pending["execution_id"]])
        self.assertEqual(len(self.backend.effects), 1)
        self.assertIsNotNone(final["finished_at"])
        self.assertIsNone(self.hold(original)["closed_at"])
        self.backend.final_available = True
        reconcile_function_budgets(self.store, self.run, self.backend)
        settled = self.hold(original)
        self.assertEqual(settled["closing"]["kind"], "settled")
        self.assertEqual(settled["closing"]["hard_overruns"], [])
        self.assertEqual(read_execution(self.store, pending["execution_id"])["result"]["usage"][0]["amount"], 1)
        total = usage_total(self.store, self.run, METER)
        self.assertEqual(total, {"amount": 1, "unit": "invocation", "pending_cost_ids": []})
        reconcile_function_budgets(self.store, self.run, self.backend)
        self.assertEqual(self.hold(original), settled)
        self.assertEqual(self.run_function(original), final)
        denied = self.run_function(self.admit("denied after final cost"))
        self.assertEqual(denied["error"]["code"], "budget_admission_rejected")
        self.assertEqual(len(self.backend.effects), 1)
        self.assertEqual(usage_total(self.store, self.run, METER)["amount"], 1)

    def test_original_hold_is_released_after_proven_limited_preparation_rejection(self):
        self.ledger(modes=("hard",))
        first = self.admit("first")
        self.backend.rejected = True
        rejected = self.run_function(first)
        self.assertEqual(rejected["error"]["code"], "budget_admission_rejected")
        self.assertEqual(rejected["attempts"], [])
        self.assertEqual(self.hold(first)["closing"]["kind"], "preparation_rejected")
        self.assertFalse(self.backend.effects)
        self.backend.rejected = False
        second = self.run_function(self.admit("another"))
        self.assertIsNone(second["error"])
        self.assertEqual(len(self.backend.effects), 1)
        self.assertEqual(usage_total(self.store, self.run, METER)["amount"], 1)

    def test_crash_between_execution_creation_and_stage_never_dispatches_unstaged_intent(self):
        self.ledger(modes=("admission",))
        original = self.admit("first")
        with patch("optpilot._function_budget.stage", side_effect=RuntimeError("controller stopped before staging")):
            with self.assertRaisesRegex(RuntimeError, "before staging"):
                self.run_function(original)
        self.assertIsNone(self.hold(original)["execution_id"])
        self.assertFalse(self.backend.effects)
        with database(self.store) as db:
            execution, = db.execute("SELECT execution_id FROM evaluation_executions").fetchone()
        result = self.run_function(original)
        self.assertEqual(result["attempts"], [execution])
        self.assertEqual(self.hold(original)["execution_id"], execution)
        self.assertEqual(len(self.backend.effects), 1)

    def test_count_enabled_docker_provider_reuses_container_and_settles_one_native_count(self):
        meter = "docker_execution_count"
        self.ledger(meter=meter)
        image, container = "sha256:" + "a" * 64, "b" * 64
        directory = self.root / "native-functions"

        def reopen():
            return DockerExecutionBackend(directory, resource_store=self.store, image_id=image,
                                          native_engine_reads=True, meter_execution_count=True)

        def unlock_inputs():
            for path in (directory / "jobs").rglob("*"):
                if path.is_dir():
                    path.chmod(0o755)

        self.backend = reopen()
        self.addCleanup(unlock_inputs)
        created = {"Id": container, "Image": image, "Created": "2026-01-01T00:00:00Z", "State": {"Status": "created"}}

        def create(name, configuration, *, before_dispatch):
            self.assertTrue(before_dispatch())
            hold = self.hold(computation)
            self.assertIsNotNone(hold["staged_at"])
            self.assertEqual(name, self.backend._name(submission))
            return 201, container

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_engine_reader") as engine:
            computation = self.admit("first")
            submission = "function:" + computation["computation_id"]
            engine.create_container.side_effect = create
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            pending = self.run_function(computation)
            engine.create_container.assert_called_once()

        self.assertIsNone(pending["finished_at"])
        hold = self.hold(computation)
        execution = read_execution(self.store, hold["execution_id"])
        self.assertEqual(execution["request"]["execution_count_limits"], {"admission": 1, "hard": 1})
        self.assertEqual(execution["backend_execution_id"], container)
        self.assertIsNone(hold["closed_at"])

        self.backend = reopen()
        exited = {**created, "State": {"Status": "exited", "ExitCode": 0, "StartedAt": "2026-01-01T00:00:00Z",
                                       "FinishedAt": "2026-01-01T00:00:01Z"}}
        envelope = {"value": raw_output(), "raw_stdout_base64": base64.b64encode(b"null").decode("ascii"), "raw_stderr_base64": ""}

        def start(identity, *, before_dispatch):
            self.assertEqual(identity, container)
            self.assertTrue(before_dispatch())
            return 204

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", side_effect=[created, exited, exited]), \
                patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, json.dumps(envelope).encode(), b"", 0)):
            engine.start_container.side_effect = start
            result = self.run_function(computation)
            engine.create_container.assert_not_called()
            engine.start_container.assert_called_once()

        self.assertEqual(result["attempts"], [hold["execution_id"]])
        self.assertIsNone(result["error"])
        self.assertEqual(self.hold(computation)["closing"]["kind"], "settled")
        self.assertEqual(usage_total(self.store, self.run, meter)["amount"], 1)
