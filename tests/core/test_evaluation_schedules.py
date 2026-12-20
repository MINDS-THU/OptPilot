"""Exercise durable Reward/Stop triggers and the measurement closure boundary."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_evaluation_measurements as measurements
import test_evaluation_system_requests as requests
from optpilot._evaluation_computations import admit_computation, computation_measurement_ids, finish_computation, read_computation
from optpilot._evaluation_measurements import finish_measurement, read_measurement, request_measurement_close, stage_measurement_end
from optpilot._evaluation_schedules import (
    admit_scheduled_computation, finish_scheduled_computation, read_schedule_state, read_schedule_triggers,
    read_scheduled_computation, read_scheduled_input,
)
from optpilot._evaluation_store import IdentityConflict

COORDINATOR = {"coordinator_id": "coordinator"}
SENDERS = {"sender_ids": ["interactive-sender"], **COORDINATOR}


def boundary(position, at):
    return {"position": position, "wall_time": at, "system_time": None}


class EvaluationSchedulesTests(unittest.TestCase):
    def setUp(self):
        fixture = requests.EvaluationSystemRequestsTest()
        original = measurements.EvaluationMeasurementTests.save

        def save(instance, document, name):
            if name == "interactive-task":
                document = deepcopy(document)
                schedule_source = {"kind": "events", "name": "sensor", "window": "interval", "take": "history"}
                document["spec"]["reward"] = {"sources": {"history": schedule_source}, "compute": instance.function,
                    "schema": {"type": ["number", "null"]}, "recipients": ["choose"], "schedule": {
                        "at_start": True, "at_end": True, "on": [{"kind": "event", "name": "sensor"},
                                                                {"kind": "event", "name": "sensor"}]}}
                document["spec"]["stop"] = {"sources": {}, "compute": instance.function,
                    "schedule": {"on": [{"kind": "event", "name": "sensor"}, {"kind": "request", "name": "work"}]}}
                if self._testMethodName.startswith("test_wall_"):
                    document["spec"]["reward"]["schedule"]["every"] = {"clock": "wall", "seconds": 2}
                    document["spec"]["stop"]["schedule"]["every"] = {"clock": "wall", "seconds": 3}
                if self._testMethodName == "test_unavailable_source_fails_without_executing":
                    schedule_source["take"] = "latest"
                if self._testMethodName == "test_request_triggers_only_after_allocation_to_this_measurement":
                    document["spec"]["stop"]["sources"]["current"] = {"kind": "request", "missing": "pass"}
            return original(instance, document, name)

        with patch.object(measurements.EvaluationMeasurementTests, "save", save):
            fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.store = fixture.store
        self.measurement = fixture.measurement["measurement_id"]

    def record(self, data, at):
        return self.f.record({"type": "event", "event": "sensor", "data": data}, at=at)

    def plan(self, trigger, *, slot="reward", at=None):
        return read_scheduled_input(self.store, self.measurement, slot=slot, trigger=trigger,
                                    decision="choose" if slot == "reward" else None, at=at, **SENDERS)

    def triggers(self, slot="reward", **kwargs):
        return read_schedule_triggers(self.store, self.measurement, slot=slot,
                                      decision="choose" if slot == "reward" else None, **SENDERS, **kwargs)

    def run_schedule(self, plan, output, at):
        saved = admit_scheduled_computation(self.store, plan, resolution={}, at=at, **COORDINATOR)
        finish_computation(self.store, saved["computation_id"], output=output, at=at)
        return read_scheduled_computation(self.store, saved["computation_id"])

    def prepare_end(self, boundary_value, at):
        row = read_measurement(self.store, self.measurement)
        if row["status"] == "running":
            request_measurement_close(self.store, self.measurement, "procedure", at=at, **COORDINATOR)
        with self.assertRaisesRegex(ValueError, "revocation is not confirmed"):
            stage_measurement_end(self.store, self.measurement, boundary=boundary_value, at=at, **COORDINATOR)
        self.f.f.confirm(self.f.f.control(row, False))
        return stage_measurement_end(self.store, self.measurement, boundary=boundary_value, at=at + 1, **COORDINATOR)

    def test_intervals_replay_pending_identity_and_use_distinct_final_phase(self):
        one, two = self.record(7, 12), self.record(8, 13)
        self.assertEqual(self.triggers(), [{"kind": "start"}])
        plan = self.plan({"kind": "start"})
        self.assertEqual(plan["source"]["input"]["sources"]["history"], {"available": True, "value": []})
        with ThreadPoolExecutor(max_workers=2) as workers:
            saved = list(workers.map(lambda _: admit_scheduled_computation(self.store, plan, resolution={}, at=15, **COORDINATOR), (1, 2)))
        identity = saved[0]["computation_id"]
        self.assertEqual(saved[1]["computation_id"], identity)
        self.assertEqual(computation_measurement_ids(self.store, identity), [self.measurement])
        self.assertEqual(self.triggers(), [{"kind": "start"}])
        self.assertEqual(read_schedule_state(self.store, self.measurement, slot="reward", decision="choose")["pending"]["input"], saved[0]["input"])
        finish_computation(self.store, identity, output=0, at=15)
        self.assertIsNone(self.plan({"kind": "record", "record_id": two}))
        self.assertEqual(self.triggers(limit=1), [{"kind": "record", "record_id": one}])
        first = self.run_schedule(self.plan(self.triggers(limit=1)[0]), 7, 16)
        second = self.run_schedule(self.plan(self.triggers(limit=1)[0]), 8, 17)
        self.assertEqual(first["source"]["evidence"]["record_ids"], [one])
        self.assertEqual(second["source"]["evidence"]["record_ids"], [two])
        self.assertEqual(second["input"]["context"]["interval"]["start"], first["proof"]["read_at"])
        self.assertEqual(self.triggers(), [])
        self.assertEqual(self.plan(first["proof"]["trigger"])["proof"], first["proof"])
        staged = self.prepare_end(second["proof"]["read_at"], 18)
        self.assertEqual(staged["status"], "closing")
        with self.assertRaisesRegex(ValueError, "Final Task.reward has not completed"):
            finish_measurement(self.store, self.measurement, at=19, **COORDINATOR)
        final = self.run_schedule(self.plan(self.triggers()[0]), None, 20)
        self.assertTrue(final["proof"]["at_end"])
        self.assertIsNone(final["data"])
        self.assertNotEqual(second["proof"]["identity"], final["proof"]["identity"])
        self.assertEqual(final["input"]["context"]["interval"], {"start": staged["end"], "end": staged["end"]})
        self.assertEqual(final["source"]["evidence"]["record_ids"], [])
        self.assertEqual(final["input"]["context"]["measurement_end"], staged["end"])
        self.assertEqual(finish_measurement(self.store, self.measurement, at=21, **COORDINATOR)["status"], "completed")
        with self.assertRaises(IdentityConflict):
            stage_measurement_end(self.store, self.measurement, boundary=boundary(2, 19), at=22, **COORDINATOR)

    def test_wall_ticks_merge_exact_record_cut_and_keep_intervals_disjoint(self):
        tied, next_record = self.record(7, 12), self.record(8, 13)
        start = self.run_schedule(self.plan({"kind": "start"}, at=16), 0, 16)
        self.assertEqual(self.triggers(at=16, limit=1), [{"kind": "record", "record_id": tied}])
        due_plan = self.plan({"kind": "periodic", "tick": 1}, at=16)
        self.assertIsNone(due_plan, "One record cut satisfies both the record trigger and its coincident deadline.")

        expected = [{"kind": "record", "record_id": tied}, {"kind": "record", "record_id": next_record},
                    {"kind": "periodic", "tick": 2}, {"kind": "periodic", "tick": 3}]
        self.assertEqual(self.triggers(at=16), expected)
        first = self.run_schedule(self.plan(expected[0], at=16), 1, 16)
        second = self.run_schedule(self.plan(expected[1], at=16), 2, 16)
        self.assertEqual(first["source"]["evidence"]["record_ids"], [tied])
        self.assertEqual(second["source"]["evidence"]["record_ids"], [next_record])
        self.assertEqual(start["proof"]["read_at"], first["input"]["context"]["interval"]["start"])
        self.assertEqual(self.triggers(at=13.99), [])
        self.assertIsNone(self.plan(expected[2], at=13.99))
        self.assertIsNone(self.plan(expected[3], at=16))

        original = self.plan(expected[2], at=16)
        pending = admit_scheduled_computation(self.store, original, resolution={}, at=16, **COORDINATOR)
        self.assertEqual(self.triggers(at=18), [expected[2]])
        self.assertEqual(self.plan(expected[2], at=18), original)
        self.assertEqual(admit_scheduled_computation(self.store, original, resolution={}, at=18,
                                                     **COORDINATOR)["computation_id"], pending["computation_id"])
        finish_computation(self.store, pending["computation_id"], output=3, at=18)
        self.assertEqual(original["source"]["input"]["context"]["interval"],
                         {"start": second["proof"]["read_at"], "end": boundary(2, 14)})
        last = self.run_schedule(self.plan(expected[3], at=18), 4, 18)
        self.assertEqual(last["input"]["context"]["interval"], {"start": boundary(2, 14), "end": boundary(2, 16)})
        self.assertEqual(last["source"]["evidence"]["record_ids"], [])
        staged = self.prepare_end(boundary(2, 16), 18)
        final = self.run_schedule(self.plan({"kind": "end"}, at=19), None, 20)
        self.assertEqual(final["input"]["context"]["interval"], {"start": staged["end"], "end": staged["end"]})
        self.assertNotEqual(last["proof"]["identity"], final["proof"]["identity"])
        self.assertEqual(self.triggers(at=30), [])
        self.assertEqual(finish_measurement(self.store, self.measurement, at=21, **COORDINATOR)["status"], "completed")

    def test_wall_stop_can_run_without_records_and_future_cut_cannot_be_admitted(self):
        trigger = {"kind": "periodic", "tick": 1}
        self.assertEqual(self.triggers("stop", at=12.99), [])
        self.assertEqual(self.triggers("stop", at=16), [trigger, {"kind": "periodic", "tick": 2}])
        plan = self.plan(trigger, slot="stop", at=13)
        self.assertEqual(plan["proof"]["read_at"], boundary(0, 13))
        forged = deepcopy(plan)
        forged["proof"]["read_at"] = boundary(0, 12.99)
        with self.assertRaisesRegex(ValueError, "fixed Task trigger"):
            admit_scheduled_computation(self.store, forged, resolution={}, at=13, **COORDINATOR)
        with self.assertRaisesRegex(ValueError, "fixed Task trigger"):
            admit_scheduled_computation(self.store, plan, resolution={}, at=12.99, **COORDINATOR)
        stopped = self.run_schedule(plan, True, 13)
        self.assertEqual(stopped["outcome"], "stop")
        self.assertEqual(read_measurement(self.store, self.measurement)["closing_reason"], "task_stop")
        self.assertEqual(self.triggers("stop", at=40), [])

    def test_stop_terminalizes_and_invalid_final_reward_keeps_first_reason(self):
        one = self.record(1, 12)
        trigger = {"kind": "record", "record_id": one}
        self.assertEqual(self.triggers("stop"), [trigger])
        stop = self.run_schedule(self.plan(trigger, slot="stop"), True, 13)
        self.assertEqual(stop["outcome"], "stop")
        self.assertEqual(read_measurement(self.store, self.measurement)["closing_reason"], "task_stop")
        end = self.prepare_end(boundary(1, 14), 14)
        final = self.run_schedule(self.plan({"kind": "end"}), "invalid", 16)
        self.assertEqual(final["outcome"], "failed")
        self.assertEqual(final["error"]["kind"], "invalid_reward_result")
        self.assertEqual(finish_scheduled_computation(self.store, final["computation_id"], at=16, **COORDINATOR), final)
        finished = finish_measurement(self.store, self.measurement, at=17, **COORDINATOR)
        self.assertEqual(finished["status"], "failed")
        self.assertEqual(finished["closing_reason"], "task_stop")
        self.assertEqual(finished["end"], end["end"])
        self.assertCountEqual([self.f.f.issue(item)["kind"] for item in finished["issues"]],
                              ["measurement_closing_failure", "scheduled_computation_failed"])

    def test_unavailable_source_fails_without_executing(self):
        plan = self.plan({"kind": "start"})
        with self.assertRaisesRegex(ValueError, "missing cannot execute"):
            admit_scheduled_computation(self.store, plan, resolution={}, at=12, **COORDINATOR)
        failed = admit_scheduled_computation(self.store, plan, at=12, **COORDINATOR)
        self.assertEqual(failed["error"]["kind"], "source_unavailable")
        self.assertEqual(read_computation(self.store, failed["computation_id"])["attempts"], [])
        self.assertEqual(read_measurement(self.store, self.measurement)["closing_reason"], "failed")

    def test_forged_cut_and_plain_computation_admission_cannot_bypass_proof(self):
        plan = self.plan({"kind": "start"})
        forged = deepcopy(plan)
        forged["source"]["input"]["context"]["read_at"]["wall_time"] += 1
        with self.assertRaisesRegex(ValueError, "differs from.*trigger"):
            admit_scheduled_computation(self.store, forged, resolution={}, at=13, **COORDINATOR)
        with self.assertRaisesRegex(ValueError, "protected trigger"):
            admit_computation(self.store, self.f.f.run, purpose="task_reward", owner_version=self.f.f.task,
                              function_pointer="/spec/reward/compute", cause_key="bogus", input={}, resolution={})
        self.assertIsNone(self.plan({"kind": "record", "record_id": "other-record"}))

    def test_request_triggers_only_after_allocation_to_this_measurement(self):
        _, record = self.f.request(at=13)
        trigger = {"kind": "record", "record_id": record}
        self.assertEqual(self.triggers("stop"), [])
        self.assertIsNone(self.plan(trigger, slot="stop"))
        self.f.assign()
        self.assertEqual(self.triggers("stop"), [trigger])
        plan = self.plan(trigger, slot="stop")
        self.assertEqual(plan["source"]["input"]["sources"]["current"], {"available": True, "value": 17})
        self.assertEqual(plan["source"]["evidence"]["record_ids"], [record])
        first = self.run_schedule(plan, False, 15)
        self.assertEqual(first["proof"]["read_at"], boundary(1, 13))
        self.assertEqual(first["outcome"], "continue")
        self.assertEqual(self.triggers("stop"), [])
        self.assertEqual(read_measurement(self.store, self.measurement)["record_ids"], [record])
        event = self.f.record({"type": "event", "event": "sensor", "data": 7}, at=16)
        later = self.plan({"kind": "record", "record_id": event}, slot="stop", at=17)
        self.assertEqual(later["source"]["input"]["sources"]["current"], {"available": False})
        self.assertEqual(later["source"]["evidence"]["record_ids"], [])
        self.assertEqual(later["source"]["missing_error"], [])
        self.assertEqual(self.plan(trigger, slot="stop", at=17), plan)

    def test_resolution_failure_freezes_inputs_and_satisfies_final_readiness(self):
        self.prepare_end(boundary(0, 12), 12)
        plan = self.plan({"kind": "end"})
        first = admit_scheduled_computation(self.store, plan, resolution_error="configuration changed", at=14, **COORDINATOR)
        again = admit_scheduled_computation(self.store, plan, resolution_error="configuration changed", at=15, **COORDINATOR)
        self.assertEqual(first, again)
        self.assertEqual(first["error"]["kind"], "function_resolution_failed")
        self.assertEqual(read_computation(self.store, first["computation_id"])["attempts"], [])
        self.assertEqual(finish_measurement(self.store, self.measurement, at=16, **COORDINATOR)["status"], "failed")
