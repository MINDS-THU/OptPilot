"""System Stop runs only at authenticated bounded callback checkpoints."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import test_evaluation_measurements as measurements
import test_evaluation_records as records
from optpilot._evaluation_advances import confirm_callback_advance, _exact_clock_poll
from optpilot._evaluation_computations import finish_computation, read_computation, record_computation_attempt
from optpilot._evaluation_measurements import bind_context_computation, read_measurement
from optpilot._evaluation_records import ingest_poll, register_callback_message_stream, register_connection
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._evaluation_schedules import (
    _system_advance_plan, admit_scheduled_computation, read_schedule_triggers, read_scheduled_computation,
    read_scheduled_input,
)
from optpilot._experiment_store import database


class SystemClockStopTests(unittest.TestCase):
    def setUp(self):
        original_save = measurements.EvaluationMeasurementTests.save
        original_environment = records.EvaluationRecordsTests.save_environment

        def save(fixture, document, name):
            if name == "task":
                document = deepcopy(document)
                document["spec"]["stop"] = {"sources": {}, "compute": fixture.function,
                    "schedule": {"every": {"clock": "system", "seconds": 1}}}
                if hasattr(self, "threshold_seconds"):
                    document["spec"]["parameters"] = True
                    document["spec"]["stop"].update({
                        "compute": {"kind": "elapsed_system_time_at_least", "version": 1},
                        "sources": {"seconds": {"kind": "parameters", "pointer": "/horizon_seconds"}},
                    })
            elif name == "instance" and hasattr(self, "threshold_seconds"):
                document = deepcopy(document)
                document["spec"]["parameters"] = {"horizon_seconds": self.threshold_seconds}
            return original_save(fixture, document, name)

        def environment(fixture, name, **kwargs):
            return original_environment(fixture, name, **{**kwargs, "mode": "create"})

        def opened(fixture, connection="connection", **kwargs):
            self.binding = {"provider_id": "clock-provider", "deployment": {
                "format": "optpilot.callback-adapter-host.v1", "environment_version": fixture.environment}}
            journal = fixture.request("open", {"mode": "create", "config": None, "initial": None, "events": ["sensor"]},
                {"system_id": "system", "connection_id": connection, "coordinator_id": "coordinator",
                 "clock_mode": "external", "boundary": records.boundary(0, 3, 0)}, run=kwargs.get("run"))
            fixture.mark_callback_wire(journal, self.binding)
            description = {**fixture.description, "extensions": {"exact_system_clock": {
                "arguments_schema": {"type": "number"}, "result_schema": {"type": "number"},
                "description": "Bounded exact system time"}}}
            value = register_connection(fixture.store, open_journal_id=journal, adapter_description=description,
                                        resolution=self.binding, at=4)
            register_callback_message_stream(fixture.store, connection_id=connection, sender_id="clock-sender",
                                             coordinator_id="coordinator", at=5)
            return journal, value

        self.f = measurements.EvaluationMeasurementTests()
        with patch.object(measurements.EvaluationMeasurementTests, "save", save), \
                patch.object(records.EvaluationRecordsTests, "save_environment", environment), \
                patch.object(records.EvaluationRecordsTests, "open", opened):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.count = 0
        self.measurement = self.f.admit()
        self.f.confirm(self.f.control(self.measurement, True))
        _, cut = self.poll(0, at=9)
        self.start = {**cut, "system_time": 0}
        self.measurement = self.f.start(self.measurement, boundary=self.start)
        context = self.f.computation(self.measurement, finished_at=11)
        bind_context_computation(self.store, self.measurement["measurement_id"], context,
                                 coordinator_id="coordinator", at=11)

    def poll(self, clock, *, at):
        cursor = "callback:clock-provider:connection:0"
        journal = self.f.fixture.poll([], after=None if self.count == 0 else cursor, cursor=cursor,
            run=self.f.run, at=at, reported=records.boundary(0, at, clock))
        self.count += 1
        self.f.fixture.mark_callback_wire(journal, self.binding)
        receipt = ingest_poll(self.store, poll_journal_id=journal, coordinator_id="coordinator", received_at=at + 1)
        return journal, receipt["ingestion_boundary"]

    def advance(self, previous, requested, actual, *, at, confirm=True, observed_at=None):
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id=f"clock-{at}",
            method="advance", params={"connection_id": "connection", "until": {
                "from_system_time": previous, "to_system_time": requested}},
            evaluation_run_id=self.f.run, environment_version=self.f.fixture.environment,
            connection_id="connection", at=at)["journal_id"]
        _, cut = self.poll(actual, at=at + 1 if observed_at is None else observed_at)
        completed_at = at + 3 if observed_at is None else max(at + 3, observed_at + 2)
        reconcile_request(self.store, journal, {"outcome": "ok", "value": {**cut, "system_time": actual}}, at=completed_at)
        self.f.fixture.mark_callback_wire(journal, self.binding)
        if confirm:
            confirmed_at = at + 4 if observed_at is None else max(at + 4, observed_at + 3)
            confirm_callback_advance(self.store, journal, **self.binding, coordinator_id="coordinator", at=confirmed_at)
        return journal, {**cut, "system_time": actual}

    def triggers(self, at):
        return read_schedule_triggers(self.store, self.measurement["measurement_id"], slot="stop",
            sender_ids=["clock-sender"], coordinator_id="coordinator", at=at)

    def plan_advance(self, previous, target, at):
        with database(self.store) as db:
            connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id='connection'").fetchone()
            return _system_advance_plan(db, connection, {"connection_id": "connection",
                "until": {"from_system_time": previous, "to_system_time": target}}, at)

    def test_partial_and_unconfirmed_advances_do_not_create_stop_ticks(self):
        self.assertEqual(self.plan_advance(0, 60, 12)[1]["until"], {"from_system_time": 0, "to_system_time": 1})
        self.advance(0, 1, .5, at=12)
        self.assertEqual(self.triggers(17), [])
        self.assertEqual(self.plan_advance(.5, 60, 17)[1]["until"], {"from_system_time": .5, "to_system_time": 1})
        journal, cut = self.advance(.5, 1, 1, at=18, confirm=False)
        self.assertEqual(self.triggers(22), [])
        confirm_callback_advance(self.store, journal, **self.binding, coordinator_id="coordinator", at=23)
        self.assertEqual(self.triggers(23), [{"kind": "periodic", "tick": 1}])
        self.assertEqual(self.plan_advance(1, 60, 24)[0], "pending")
        plan = read_scheduled_input(self.store, self.measurement["measurement_id"], slot="stop",
            trigger={"kind": "periodic", "tick": 1}, sender_ids=["clock-sender"],
            coordinator_id="coordinator", at=24)
        self.assertEqual(plan["proof"]["read_at"], cut)
        saved = admit_scheduled_computation(self.store, plan, resolution={}, coordinator_id="coordinator", at=25)
        self.assertEqual(self.plan_advance(1, 60, 26)[0], "pending")
        finish_computation(self.store, saved["computation_id"], output=False, at=26)
        self.assertEqual(self.plan_advance(1, 60, 27)[1]["until"], {"from_system_time": 1, "to_system_time": 2})
        self.assertEqual(read_scheduled_input(self.store, self.measurement["measurement_id"], slot="stop",
            trigger={"kind": "periodic", "tick": 1}, sender_ids=["clock-sender"], coordinator_id="coordinator", at=28), plan)

    def test_same_wall_time_exact_checkpoints_still_trigger_system_stop(self):
        # A simulated/coarse wall clock can give consecutive authenticated
        # checkpoints the same data-availability cut while the model clock
        # continues to advance.
        self.advance(0, 0.5, 0.5, at=12, observed_at=20)
        self.advance(0.5, 1, 1, at=12.5, observed_at=20)
        self.assertEqual(self.triggers(25), [{"kind": "periodic", "tick": 1}])

    def test_stop_closes_at_exact_tick_and_retains_original_boundary(self):
        _, cut = self.advance(0, 1, 1, at=12)
        plan = read_scheduled_input(self.store, self.measurement["measurement_id"], slot="stop",
            trigger={"kind": "periodic", "tick": 1}, sender_ids=["clock-sender"], coordinator_id="coordinator", at=17)
        saved = admit_scheduled_computation(self.store, plan, resolution={}, coordinator_id="coordinator", at=18)
        finish_computation(self.store, saved["computation_id"], output=True, at=19)
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["closing_reason"], "task_stop")
        self.assertEqual(plan["proof"]["read_at"], cut)
        self.assertEqual(self.plan_advance(1, 2, 20)[0], "pending")

    def test_plain_poll_cannot_trigger_stop_or_forge_start_clock(self):
        _, cut = self.poll(1, at=12)
        self.assertEqual(self.triggers(14), [])
        with database(self.store) as db:
            self.assertEqual(_exact_clock_poll(db, "connection", cut, "coordinator"), {**cut, "system_time": 1})
            self.assertIsNone(_exact_clock_poll(db, "connection", {**cut, "wall_time": 100}, "coordinator"))
        self.assertEqual(self.plan_advance(9, 10, 15)[0], "rejected")

    def test_fresh_authenticated_poll_cannot_regress_behind_confirmed_advance(self):
        self.advance(0, 1, 1, at=12)
        _, regressed = self.poll(0, at=30)
        with database(self.store) as db, self.assertRaisesRegex(ValueError, "clock regressed"):
            _exact_clock_poll(db, "connection", regressed, "coordinator")

    def test_exact_advance_scan_uses_the_clock_range_index(self):
        query = """SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND method='advance'
            AND connection_id=? AND json_type(progress_json,'$.system_advance')='object'
            AND json_extract(progress_json,'$.system_advance.boundary.system_time')>?
            AND json_extract(progress_json,'$.system_advance.boundary.position')>=?
            AND json_extract(progress_json,'$.system_advance.boundary.wall_time')>=?
            AND json_extract(progress_json,'$.system_advance.confirmed_at')<=? ORDER BY rowid"""
        with database(self.store) as db:
            plan = [row["detail"] for row in db.execute(
                "EXPLAIN QUERY PLAN " + query, ("connection", 0, 0, 0, 100))]
        self.assertTrue(any("evaluation_requests_exact_advance_clock" in item for item in plan), plan)


class SystemClockThresholdTests(unittest.TestCase):
    def fixture(self, threshold):
        fixture = SystemClockStopTests()
        fixture.threshold_seconds = threshold
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def plan(self, fixture, tick, at):
        return read_scheduled_input(fixture.store, fixture.measurement["measurement_id"], slot="stop",
            trigger={"kind": "periodic", "tick": tick}, sender_ids=["clock-sender"], coordinator_id="coordinator", at=at)

    def test_threshold_commits_each_original_checkpoint_and_replays_after_close(self):
        fixture = self.fixture(3)
        fixture.advance(0, 1, 0.5, at=12)
        self.assertIsNone(self.plan(fixture, 1, 16))
        fixture.poll(1, at=17)
        self.assertIsNone(self.plan(fixture, 1, 19))
        journal, first_cut = fixture.advance(0.5, 1, 1, at=20, confirm=False)
        self.assertIsNone(self.plan(fixture, 1, 24))
        confirm_callback_advance(fixture.store, journal, **fixture.binding, coordinator_id="coordinator", at=25)
        previous = fixture.start
        computations = []
        for tick, at in ((1, 26), (2, 32), (3, 38)):
            if tick == 1:
                cut = first_cut
            else:
                journal, cut = fixture.advance(tick - 1, tick, tick, at=at - 5)
            plan = self.plan(fixture, tick, at)
            self.assertEqual(plan["proof"]["read_at"], cut)
            self.assertEqual(plan["source"]["input"]["context"]["interval"], {"start": previous, "end": cut})
            receipt = lookup_request(fixture.store, journal)["progress"]["system_advance"]
            original = {"advance_journal_id": journal, "poll_journal_id": receipt["poll_journal_id"]}
            self.assertEqual(plan["proof"]["system_advance"], original)
            with self.assertRaisesRegex(ValueError, "comes from its original Advance and poll"):
                admit_scheduled_computation(fixture.store, plan, resolution={}, coordinator_id="coordinator", at=at)
            saved = admit_scheduled_computation(fixture.store, plan, coordinator_id="coordinator", at=at)
            raw = read_computation(fixture.store, saved["computation_id"])
            self.assertIs(raw["output"], tick == 3)
            self.assertEqual(raw["attempts"], [])
            self.assertTrue(all(raw["resolution"][key] == value for key, value in original.items()))
            self.assertEqual(read_scheduled_computation(fixture.store, raw["computation_id"]), saved)
            self.assertIsNone(self.plan(fixture, tick + 1, at + 0.5))
            previous = cut
            computations.append(raw["computation_id"])

        self.assertEqual(len(set(computations)), 3)
        self.assertEqual(read_measurement(fixture.store, fixture.measurement["measurement_id"])["closing_reason"], "task_stop")
        self.assertEqual(admit_scheduled_computation(fixture.store, plan, coordinator_id="coordinator", at=39), saved)
        with self.assertRaisesRegex(ValueError, "no backend execution attempt"):
            record_computation_attempt(fixture.store, computations[-1], "not-an-execution")
        with database(fixture.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_computations WHERE purpose='task_stop'").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_invalid_threshold_data_fails_at_confirmed_checkpoint(self):
        for seconds in (True, 0, -1, 1.5, "3"):
            with self.subTest(seconds=seconds):
                fixture = self.fixture(seconds)
                fixture.advance(0, 1, 1, at=12)
                plan = self.plan(fixture, 1, 18)
                saved = admit_scheduled_computation(fixture.store, plan, coordinator_id="coordinator", at=19)
                self.assertEqual(saved["outcome"], "failed")
                self.assertEqual(saved["error"]["kind"], "invalid_stop_threshold")
                self.assertEqual(read_measurement(fixture.store, fixture.measurement["measurement_id"])["closing_reason"], "failed")
