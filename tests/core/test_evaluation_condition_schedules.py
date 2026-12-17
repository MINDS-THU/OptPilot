"""Verify scheduled ConditionCheck inputs, retained evidence, and closure."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import test_evaluation_measurements as measurements
import test_evaluation_system_requests as requests
from test_evaluation_schedules import COORDINATOR, SENDERS, boundary
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_measurements import (
    finish_measurement, read_measurement, request_measurement_close, stage_measurement_end,
)
from optpilot._evaluation_schedules import (
    admit_scheduled_computation, finish_scheduled_computation, read_schedule_state,
    read_schedule_triggers, read_scheduled_input,
)

CONDITION = {"slot": "condition", "condition_index": 0}
CHECK_POINTER = "/spec/background/checks/0/compute"


class EvaluationConditionSchedulesTests(unittest.TestCase):
    def setUp(self):
        fixture = requests.EvaluationSystemRequestsTest()
        self.addCleanup(fixture.doCleanups)
        original_save = measurements.EvaluationMeasurementTests.save

        def save(instance, document, name):
            if name == "interactive-instance":
                document = deepcopy(document)
                document["spec"]["background"]["checks"] = [{
                    "sources": {"history": {"kind": "events", "name": "sensor", "window": "system", "take": "history"}},
                    "compute": instance.function,
                    "schedule": {"at_start": True, "at_end": True, "on": [{"kind": "event", "name": "sensor"}]},
                }]
            return original_save(instance, document, name)

        def running(instance):
            measurement = instance.admit()
            instance.confirm(instance.control(measurement, True))
            measurement_id = measurement["measurement_id"]
            cut = boundary(0, 9)
            initial = admit_computation(
                instance.store, instance.run, purpose="initial_check", owner_version=instance.instance,
                function_pointer=CHECK_POINTER, cause_key="condition-0-initial", resolution={},
                source_measurement_id=measurement_id, input={
                    "sources": {"history": {"available": True, "value": []}},
                    "context": {"measurement_id": measurement_id, "measurement_start": None,
                                "measurement_end": None, "read_at": cut, "interval": {"start": cut, "end": cut}},
                },
            )
            self.initial_id = initial["computation_id"]
            finish_computation(instance.store, self.initial_id, output=True, at=9)
            return instance.start(measurement, condition_computation_ids=[self.initial_id])

        fixture_class = measurements.EvaluationMeasurementTests
        with patch.object(fixture_class, "save", save), patch.object(fixture_class, "running", running):
            fixture.setUp()
        self.fixture = fixture
        self.store = fixture.store
        self.measurement = fixture.measurement["measurement_id"]

    def triggers(self, at):
        return read_schedule_triggers(self.store, self.measurement, at=at, **CONDITION, **SENDERS)

    def plan(self, trigger, at):
        return read_scheduled_input(self.store, self.measurement, trigger=trigger, at=at, **CONDITION, **SENDERS)

    def admit(self, plan, at):
        return admit_scheduled_computation(self.store, plan, resolution={}, at=at, **COORDINATOR)

    def settle(self, pending, at, **result):
        identity = pending["computation_id"]
        finish_computation(self.store, identity, at=at, **result)
        return finish_scheduled_computation(self.store, identity, at=at, **COORDINATOR)

    def event(self, data, at):
        record = self.fixture.record({"type": "event", "event": "sensor", "data": data}, at=at)
        return {"kind": "record", "record_id": record}

    def stage_end(self, cut, at):
        row = read_measurement(self.store, self.measurement)
        if row["status"] == "running":
            row = request_measurement_close(self.store, self.measurement, "procedure", at=at, **COORDINATOR)
        fixture = self.fixture.f
        fixture.confirm(fixture.control(row, False))
        stage_measurement_end(self.store, self.measurement, boundary=cut, at=at + 1, **COORDINATOR)

    def test_initial_check_serves_start_and_regular_checks_use_exact_cuts(self):
        self.assertEqual(self.triggers(11), [])
        self.assertIsNone(self.plan({"kind": "start"}, 11))
        self.assertEqual(read_measurement(self.store, self.measurement)["condition_records"], [self.initial_id])

        first, second = self.event(7, 12), self.event(8, 13)
        first_cut, second_cut = boundary(1, 12), boundary(2, 13)
        self.assertEqual(self.triggers(14), [first, second])
        self.assertIsNone(self.plan(second, 14))
        first_plan = self.plan(first, 14)
        self.assertEqual(first_plan["proof"]["condition_index"], 0)
        self.assertEqual(first_plan["proof"]["read_at"], first_cut)
        self.assertEqual(first_plan["source"]["owner_version"], self.fixture.f.instance)
        self.assertEqual(first_plan["source"]["function_pointer"], CHECK_POINTER)
        self.assertEqual(first_plan["source"]["input"]["context"]["interval"],
                         {"start": boundary(0, 10), "end": first_cut})
        self.assertEqual(first_plan["source"]["evidence"]["record_ids"], [first["record_id"]])

        pending = self.admit(first_plan, 14)
        self.assertEqual(self.triggers(15), [first])
        self.assertEqual(self.plan(first, 15), first_plan)
        self.assertEqual(self.admit(first_plan, 15), pending)
        state = read_schedule_state(self.store, self.measurement, **CONDITION)
        self.assertEqual(state["pending"], pending)
        self.assertEqual(self.settle(pending, 15, output=True)["outcome"], "pass")

        second_plan = self.plan(second, 16)
        self.assertEqual(second_plan["proof"]["read_at"], second_cut)
        self.assertEqual(second_plan["source"]["input"]["context"]["interval"], {"start": first_cut, "end": second_cut})
        history = second_plan["source"]["input"]["sources"]["history"]
        self.assertTrue(history["available"])
        self.assertEqual([record["record_id"] for record in history["value"]], [first["record_id"], second["record_id"]])
        done = self.settle(self.admit(second_plan, 16), 16, output=True)
        self.assertEqual(done["outcome"], "pass")
        self.assertEqual(self.triggers(16), [])
        self.assertEqual(read_measurement(self.store, self.measurement)["condition_records"],
                         [self.initial_id, pending["computation_id"], done["computation_id"]])

    def test_pending_regular_and_required_final_checks_block_measurement_sealing(self):
        event = self.event(7, 12)
        regular = self.admit(self.plan(event, 13), 13)
        end = boundary(1, 14)
        self.stage_end(end, 14)

        self.assertEqual(self.triggers(15), [event])
        with self.assertRaisesRegex(ValueError, "ConditionCheck has a pending computation"):
            finish_measurement(self.store, self.measurement, at=15, **COORDINATOR)
        self.settle(regular, 15, output=True)
        self.assertEqual(self.triggers(15), [{"kind": "end"}])
        with self.assertRaisesRegex(ValueError, "Final ConditionCheck has not completed"):
            finish_measurement(self.store, self.measurement, at=15, **COORDINATOR)

        final = self.admit(self.plan({"kind": "end"}, 16), 16)
        self.assertTrue(final["proof"]["at_end"])
        self.assertEqual(final["input"]["context"]["measurement_end"], end)
        self.assertEqual(final["input"]["context"]["interval"], {"start": boundary(1, 12), "end": end})
        self.assertEqual(final["source"]["evidence"]["record_ids"], [event["record_id"]])
        with self.assertRaisesRegex(ValueError, "ConditionCheck has a pending computation"):
            finish_measurement(self.store, self.measurement, at=16, **COORDINATOR)
        self.assertEqual(self.settle(final, 17, output=True)["outcome"], "pass")
        finished = finish_measurement(self.store, self.measurement, at=18, **COORDINATOR)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["condition_records"], [self.initial_id, regular["computation_id"], final["computation_id"]])

    def test_false_regular_check_marks_measurement_failed(self):
        event = self.event(7, 12)
        check = self.settle(self.admit(self.plan(event, 13), 13), 13, output=False)
        self.assertEqual(check["outcome"], "condition_not_met")
        closing = read_measurement(self.store, self.measurement)
        self.assertEqual(closing["status"], "closing")
        self.assertEqual(closing["closing_reason"], "failed")
        self.assertIn("condition_not_met", [self.fixture.f.issue(item)["kind"] for item in closing["issues"]])
        self.assertEqual(self.triggers(13), [])
        self.stage_end(boundary(1, 14), 14)
        self.settle(self.admit(self.plan({"kind": "end"}, 15), 15), 15, output=True)
        self.assertEqual(finish_measurement(self.store, self.measurement, at=16, **COORDINATOR)["status"], "failed")

    def test_failed_final_execution_preserves_reason_and_seals_as_failed(self):
        self.stage_end(boundary(0, 12), 12)
        error = {"kind": "execution_error", "message": "condition exited without a result"}
        check = self.settle(self.admit(self.plan({"kind": "end"}, 14), 14), 14, error=error)
        self.assertEqual(check["outcome"], "failed")
        self.assertEqual(check["error"], error)
        finished = finish_measurement(self.store, self.measurement, at=15, **COORDINATOR)
        self.assertEqual(finished["status"], "failed")
        self.assertEqual(finished["closing_reason"], "procedure")
        self.assertIn("scheduled_computation_failed", [self.fixture.f.issue(item)["kind"] for item in finished["issues"]])
