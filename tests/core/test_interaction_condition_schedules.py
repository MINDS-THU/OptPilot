"""Drive initial and scheduled ConditionChecks through the callback coordinator."""

from functools import partial
import unittest
from unittest.mock import patch

import test_evaluation_measurements as fixtures
from test_batch_orchestration import FunctionDouble, HostDouble
from test_evaluation_preparation import PreparationTransport
from test_evaluation_records import message
from optpilot._evaluation_computations import finish_computation, read_computation
from optpilot._evaluation_measurements import read_measurement, request_measurement_close
from optpilot._evaluation_records import read_message_records
from optpilot._evaluation_schedules import read_schedule_state
from optpilot._interaction_coordinator import InteractionCoordinator


class InteractionConditionScheduleTest(unittest.TestCase):
    def setup_case(self, *, schedule=None, output=True, with_evidence=True):
        self.fixture = fixtures.EvaluationMeasurementTests()
        save = self.fixture.save

        def add_condition(doc, name):
            if name == "instance":
                check = {"sources": {"sensor": {"kind": "events", "name": "sensor", "take": "latest", "window": "system"}},
                         "compute": self.fixture.function}
                if schedule is not None:
                    check["schedule"] = schedule
                doc["spec"]["background"]["checks"] = [check]
            if name == "measurement-evaluation":
                records = self.fixture.fixture
                records.environment = records.save_environment("created-condition-environment", mode="create")
                records.open = partial(records.open, mode="create")
                doc["spec"]["environments"]["lab"] = records.environment
            return save(doc, name)

        with patch.object(self.fixture, "save", side_effect=add_condition):
            self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.identity = self.fixture.admit()["measurement_id"]
        host = HostDouble()
        environment = self.fixture.fixture.environment
        self.transport = PreparationTransport(self.store, environment, host)
        if with_evidence:
            self.transport.poll_messages.append([message(sender="adapter", message_id="startup-sensor")])
        self.coordinator = InteractionCoordinator(self.store, self.fixture.run, host=host, transport=self.transport,
            environment_version=environment, coordinator_id="coordinator", function_backend=None, candidates=None)
        self.fixture.fixture.stream(self.coordinator.core_sender("connection"))
        self.fixture.fixture.stream("adapter")
        trial = FunctionDouble(self.coordinator, output)
        context = FunctionDouble(self.coordinator, None)
        self.coordinator.function = lambda **kwargs: (context if kwargs["purpose"] == "context" else trial)(**kwargs)

    def state(self):
        return read_schedule_state(self.store, self.identity, slot="condition", condition_index=0)

    def test_initial_start_check_is_coalesced_and_pending_final_failure_is_recovered(self):
        self.setup_case(schedule={"at_start": True, "at_end": True, "every": {"clock": "wall", "seconds": 0.000001}})
        started = self.coordinator.advance(self.identity)
        self.assertEqual(started["status"], "running")
        self.assertEqual(len(started["condition_records"]), 1)
        initial = read_computation(self.store, started["condition_records"][0])
        self.assertEqual(initial["purpose"], "initial_check")
        self.assertIsNone(initial["input"]["context"]["measurement_start"])

        calls = []

        def run(store, computation_id, *, backend):
            saved = read_computation(store, computation_id)
            calls.append(computation_id)
            if saved["input"]["context"]["measurement_end"] is None:
                return finish_computation(store, computation_id, output=True)
            return saved  # The same final computation will be recovered after closing returns.

        with patch("optpilot._interaction_coordinator.resolve_function_runtime", return_value={}), \
             patch("optpilot._interaction_coordinator.run_computation", side_effect=run):
            self.coordinator.tick_channels()
            regular = self.state()["last_regular"]
            self.assertEqual(regular["proof"]["trigger"], {"kind": "periodic", "tick": 1})
            self.assertEqual(regular["input"]["context"]["interval"]["start"], started["start"])
            request_measurement_close(self.store, self.identity, "procedure", coordinator_id="coordinator")
            waiting = self.coordinator.advance(self.identity)
            self.assertEqual(waiting["status"], "closing")
            final = self.state()["pending"]
            self.assertEqual(final["proof"]["trigger"], {"kind": "end"})
            self.assertEqual(final["input"]["context"]["interval"],
                             {"start": regular["proof"]["read_at"], "end": waiting["end"]})
            finish_computation(self.store, final["computation_id"], output=False)
            settled = self.coordinator.advance(self.identity)

        self.assertEqual(settled["status"], "failed")
        self.assertEqual(settled["end"], waiting["end"])
        self.assertEqual(settled["condition_records"], [
            initial["computation_id"], regular["computation_id"], final["computation_id"]])
        self.assertEqual(calls, [regular["computation_id"], final["computation_id"]])
        self.assertEqual(self.state()["final"]["outcome"], "condition_not_met")
        self.assertEqual(read_measurement(self.store, self.identity), settled)

    def initial_check(self, measurement):
        computation_id, = measurement["condition_records"]
        computation = read_computation(self.store, computation_id)
        record, = [item for item in read_message_records(self.store, "system") if item["message_id"] == "startup-sensor"]
        self.assertEqual(computation["purpose"], "initial_check")
        self.assertIsNone(computation["input"]["context"]["measurement_start"])
        self.assertEqual(computation["input"]["sources"]["sensor"], {"available": True, "value": record})
        self.assertIn(record["record_id"], measurement["record_ids"])
        return computation

    def test_initial_check_true_starts_measurement_with_committed_sensor_record(self):
        self.setup_case()
        measurement = self.coordinator.advance(self.identity)
        self.assertEqual(measurement["status"], "running")
        computation = self.initial_check(measurement)
        self.assertIs(computation["output"], True)
        self.assertLessEqual(computation["input"]["context"]["read_at"]["wall_time"], measurement["start"]["wall_time"])

    def test_false_initial_check_retains_evidence_and_releases_control_without_start(self):
        self.setup_case(output=False)
        self.assertEqual(self.coordinator.advance(self.identity)["status"], "closing")
        measurement = self.coordinator.advance(self.identity)
        self.assertEqual(measurement["status"], "failed")
        self.assertIsNone(measurement["start"])
        self.assertIsNone(measurement["end"])
        self.assertIs(self.initial_check(measurement)["output"], False)
        self.assertFalse(any(assignment["active"] for assignment in measurement["assignments"]))
        self.assertEqual(self.transport.submissions, [])

    def test_missing_initial_check_source_blocks_start_and_retains_issue(self):
        self.setup_case(with_evidence=False)
        self.assertEqual(self.coordinator.advance(self.identity)["status"], "closing")
        measurement = self.coordinator.advance(self.identity)
        self.assertEqual(measurement["status"], "failed")
        self.assertIsNone(measurement["start"])
        self.assertEqual(measurement["condition_records"], [])
        issue, = self.fixture.fixture.issues()
        self.assertEqual(measurement["issues"], [issue["issue_id"]])
        self.assertEqual(issue["evidence"]["sources"]["missing_error"], ["sensor"])
