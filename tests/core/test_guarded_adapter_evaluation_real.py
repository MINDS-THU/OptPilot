"""Opt-in full job-shop Evaluation with independently monitored Adapter and Procedure."""

from contextlib import ExitStack
from functools import lru_cache
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_docker_execution_deadline_real as native
import test_guarded_procedure_real as procedure
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._evaluation_execution_deadlines import hard_terminal
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_wall_time import read_wall_time
from optpilot._experiment_store import database, read_database
from optpilot._guarded_batch_adapter import GuardedAdapterDeployment
from optpilot.adapter_runtime import received_receipt
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1" and
    os.environ.get("OPTPILOT_TEST_GUARDED_BATCH") == "1" and os.environ.get("OPTPILOT_TEST_ADAPTER_DEPS"),
    "opt-in guarded Evaluation requires fixed Linux dependencies")
class GuardedAdapterEvaluationTests(unittest.TestCase):
    metered = False
    configure = procedure.GuardedProcedureTests.configure
    finish = procedure.GuardedProcedureTests.finish
    assert_actual_results = procedure.GuardedProcedureTests.assert_actual_results
    daemon_clock = native.RealHardDeadlineTests.daemon_clock
    _only_known_gate = procedure.GuardedProcedureTests._only_known_gate
    evidence = procedure.GuardedProcedureTests.evidence

    def setUp(self):
        procedure.GuardedProcedureTests.setUp(self)
        self.adapter = DockerExecutionBackend(self.root / "native-adapter", resource_store=self.store,
            image_id=self.image, hard_wall_time=True, native_engine_reads=True, timeout_seconds=300)
        self.deployment = GuardedAdapterDeployment(self.adapter, freeze_directory(
            self.store, Path(os.environ["OPTPILOT_TEST_ADAPTER_DEPS"])))
        documents = self.fixture["documents"]
        environment = documents["environment"]
        environment["spec"]["implementation"]["command"] = ["python", "-m", "optpilot._batch_adapter_guarded"]
        evaluation = documents["evaluation"]
        evaluation["spec"]["environments"]["job_shop"] = register_definition(
            self.store, environment, artifact_id="guarded-environment")["ref"]
        for limit, seconds in zip(evaluation["spec"]["budget"]["limits"], [175, 125, 190]):
            limit["limit"] = seconds
        self.launch["evaluation"] = register_definition(self.store, evaluation, artifact_id="guarded-evaluation")["ref"]

    def cleanup(self):
        try:
            procedure.GuardedProcedureTests.cleanup(self)
        finally:
            if hasattr(self, "adapter"):
                self.backend = self.adapter
                native.RealHardDeadlineTests.cleanup(self)

    def launch_runner(self):
        self.runner = BatchEvaluationRunner(self.store, self.launch["evaluation"], self.launch["runtime"],
            state_dir=self.root / "controller", simulation_backend=self.backend, procedure_backend=self.procedure,
            function_backend=self.functions, initialization_schema=self.launch["initialization_schema"],
            run_id=self.launch["run_id"], guarded_adapter=self.deployment)
        return self.runner

    open = launch_runner

    def test_controller_loss_after_confirmed_system_close(self):
        self.check_controller_loss(leave_open=False)

    def test_controller_loss_with_open_system(self):
        self.check_controller_loss(leave_open=True)

    def test_controller_loss_during_dispatch_decision(self):
        record = self.check_controller_loss(leave_open=True, running_call=True)
        worker = read_execution(self.store, record["active_worker"]["execution_id"])
        native = worker["state"]["native"]
        self.assertEqual(worker["backend_execution_id"], record["active_worker"]["container"])
        self.assertEqual(native["state"]["StartedAt"], record["active_worker"]["started"])
        self.assertTrue(hard_terminal(worker))
        self.assertEqual(native["state"]["Pid"], 0)
        self.assertEqual(native["restart_count"], 0)
        self.assertIn(worker["state"]["status"], ("failed", "cancelled"))
        self.assertLess(record["exit_observed_at"], worker["updated_at"])
        self.assertLessEqual(worker["updated_at"], record["executor_close"]["received_at"])
        with read_database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions WHERE submission_id LIKE 'batch:%'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='cancel_call'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE terminal_json IS NULL").fetchone()[0], 0)
            measurement, = db.execute("SELECT measurement_id,status FROM evaluation_measurements")
            self.assertEqual(measurement["status"], "failed")
            measure, = db.execute("SELECT terminal_json FROM evaluation_requests WHERE channel='service' AND method='measure'")
            self.assertEqual(json.loads(measure[0]), {"outcome": "ok", "value": measurement["measurement_id"]})
            control, = db.execute("SELECT active,revision,pending_journal_id FROM evaluation_control_assignments")
            self.assertEqual(tuple(control), (0, 2, None))
            candidate, = db.execute("SELECT closed_at FROM evaluation_candidate_runs")
            self.assertIsNotNone(candidate[0])
            call, = db.execute("SELECT state_json FROM evaluation_calls")
            state = json.loads(call[0])
            self.assertFalse(state["uncertainty"])
            self.assertIn(state["status"], ("failed", "cancelled"))
        with self.procedure.store.database() as db:
            result, = db.execute("SELECT reply,terminal FROM requests WHERE request_id='measure1'")
            self.assertEqual(result["terminal"], 1)
            self.assertEqual(json.loads(result["reply"]), {"id": "measure1", **json.loads(measure[0])})
        print(json.dumps({**record, "worker_native": native, "call": state, "candidate_closed": candidate[0],
                         "measurement": dict(measurement), "revocation": dict(control)}), flush=True)

    def test_simultaneous_stop_cannot_confirm_open_system(self):
        record = procedure.GuardedProcedureTests.exercise_controller_loss(self, leave_open=True, pause_until_stop=True)
        with read_database(self.store) as db:
            connection, = db.execute("SELECT connection_id,disconnected_at,termination_confirmed_at FROM evaluation_connections")
            self.assertEqual(tuple(connection)[1:], (None, None))
            self.assertIsNone(db.execute("SELECT 1 FROM evaluation_requests WHERE method IN ('close','close_system')").fetchone())
            self.assertIsNone(db.execute("SELECT sealed_at FROM evaluation_runs WHERE id=?", (self.launch["run_id"],)).fetchone()[0])
        pending = evaluation_close_blockers(self.store, self.launch["run_id"])
        self.assertEqual([b["path"] for b in pending], ["connections/" + connection[0]] * 2)
        for name in ("execution", "adapter_execution"):
            saved = read_execution(self.store, record[name])
            self.assertTrue(hard_terminal(saved))
            self.assertEqual(saved["state"]["native"]["state"]["Pid"], 0)
            self.assertEqual(saved["state"]["native"]["restart_count"], 0)
            record[name + "_native"] = saved["state"]["native"]
        print(json.dumps({**record, "blockers": pending, "mechanism_only": True, "production_refused": True,
                          "substituted_vm_clock": True}), flush=True)

    def check_controller_loss(self, *, leave_open, running_call=False):
        record = procedure.GuardedProcedureTests.exercise_controller_loss(self, leave_open=leave_open, running_call=running_call)
        submission = "adapter:" + self.launch["run_id"]
        with database(self.store) as db:
            execution_id, = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                                       (self.adapter.backend_id, submission)).fetchone()
            connection_id, disconnected, terminated = db.execute(
                "SELECT connection_id,disconnected_at,termination_confirmed_at FROM evaluation_connections").fetchone()
            close_id, = [r[0] for r in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND method='close'")]
        connection = {"disconnected_at": disconnected, "termination_confirmed_at": terminated}
        saved = read_execution(self.store, execution_id)
        self.assertEqual(execution_id, record["adapter_execution"])
        self.assertEqual(set(record["time_namespaces"]), {"adapter", "procedure", "worker"})
        self.assertTrue(hard_terminal(saved))
        self.assertEqual(saved["state"]["status"], "succeeded" if leave_open else "failed")
        self.assertEqual(saved["request"]["hard_deadline"], record["deadline"])
        self.assertLessEqual(saved["updated_at"], record["sealed"])
        if leave_open:
            if not running_call:
                self.assertEqual(len(record["workers"]), 1)
            self.assertLess(record["exit_observed_at"], min(connection.values()))
            self.assertLessEqual(max(connection.values()), record["activity_ended_at"])
            close = lookup_request(self.store, close_id)
            self.assertEqual(close["request_id"], "batch:cleanup:" + self.launch["run_id"] + ":" + connection_id)
            self.assertIsNone(close["parent_journal_id"])
            self.assertEqual(close["params"], {"connection_id": connection_id, "action": "terminate"})
            receipt = received_receipt(self.store, close_id)
            self.assertEqual(receipt["result"], {"outcome": "ok", "value": {"disconnected": True, "terminated": True}})
            self.assertLess(record["exit_observed_at"], receipt["received_at"])
            self.assertLessEqual(receipt["received_at"], min(connection.values()))
            record["executor_close"] = receipt
        else:
            self.assertLessEqual(max(connection.values()), record["exit_observed_at"])
        terminal = saved["state"]["native"]
        self.assertTrue(terminal["hard_stop"]["on_time"])
        self.assertEqual(terminal["state"]["Pid"], 0)
        self.assertEqual(terminal["restart_count"], 0)
        released = self.adapter.journal.read(submission)["host_release_intent"]
        self.assertEqual(released["container_id"], saved["backend_execution_id"])
        self.assertEqual(released["deadline"], record["deadline"])
        self.assertEqual(released["started_at"], terminal["state"]["StartedAt"])
        with self.adapter.journal.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0], 1)
        record.update(connection=connection, adapter={"id": saved["backend_execution_id"],
                      "native": terminal, "confirmed": saved["updated_at"], "release_intents": 1})
        if not running_call:
            print(json.dumps(record), flush=True)
        return record

    def test_adapter_procedure_and_workers(self):
        with self.assertRaisesRegex(ValueError, "M2 does not enforce this budget limit"):
            self.launch_runner()
        clocks = {}
        @lru_cache(maxsize=3)
        def probe(name):
            value = self.daemon_clock()
            if clocks:
                self.assertEqual(value["boot_id"], clocks["adapter"]["boot_id"])
            clocks[name] = value
            return value

        with ExitStack() as stack:
            for name, provider in (("adapter", self.adapter), ("procedure", self.isolated), ("worker", self.backend)):
                self.assertEqual(provider.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
                stack.enter_context(patch.object(provider, "_qualified_hard_clock_basis", side_effect=lambda key=name: probe(key)))
            stack.enter_context(patch("optpilot._batch_runner.require_batch_support", self._only_known_gate))
            self.launch_runner()
            adapter, procedure_id = self.runner.host.execution_id, self.runner.procedure_execution_id
            provider = self.runner.host.provider_id
            self.runner.close()
            self.launch_runner()
            self.assertEqual((self.runner.host.execution_id, self.runner.procedure_execution_id, self.runner.host.provider_id),
                             (adapter, procedure_id, provider))
            result = self.finish()
        self.assert_actual_results(result)
        deadline = read_wall_time(self.store, self.runner.run_id)["deadlines"]["hard"]
        self.assertLess(result["run"]["sealed_at"], deadline)
        with database(self.store) as db:
            executions = [read_execution(self.store, row[0]) for row in db.execute(
                "SELECT execution_id FROM evaluation_executions ORDER BY created_at")]
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores ORDER BY accepted_order")]
            services = [row[0] for row in db.execute("SELECT method FROM evaluation_requests WHERE channel='service' ORDER BY rowid")]
            connection = dict(db.execute("SELECT disconnected_at,termination_confirmed_at FROM evaluation_connections").fetchone())
        self.assertEqual(len(executions), 26)
        self.assertEqual(len({item["backend_execution_id"] for item in executions}), len(executions))
        self.assertTrue(all(hard_terminal(item) and item["state"]["status"] == "succeeded" and
                            item["request"]["hard_deadline"] <= deadline for item in executions))
        for item in executions[:2]:
            self.assertEqual(item["request"]["hard_deadline"], deadline)
            self.assertLessEqual(item["updated_at"], result["run"]["sealed_at"])
        self.assertEqual([item["execution_id"] for item in executions[:2]], [adapter, procedure_id])
        for backend in (self.adapter, self.isolated):
            with backend.journal.database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0], 1)
        print(json.dumps({"mechanism_only": True, "production_refused": True, "substituted_vm_clock": True,
            "time_namespaces": {name: proof["time_namespace"] for name, proof in clocks.items()},
            "admitted": result["run"]["admitted_at"], "deadline": deadline, "sealed": result["run"]["sealed_at"],
            "connection": connection, "services": services, "scores": scores, "provider": provider,
            "adapter_and_procedure": [dict(id=item["backend_execution_id"], native=item["state"]["native"],
                confirmed=item["updated_at"]) for item in executions[:2]],
            "workers": [item["backend_execution_id"] for item in executions[2:]]}), flush=True)
