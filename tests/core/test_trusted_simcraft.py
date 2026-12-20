"""Lightweight checks for opt-in SimCraft decisions. No external workers or SDK."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema.exceptions import ValidationError

import test_evaluation_measurements as measurements
from test_simcraft_runner import boundary, queue

from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._evaluation_measurements import (
    MeasurementSubmissionConflict, admit_measurement, measurement_submission_key, read_measurement,
)
from optpilot._experiment_store import database, evaluation_connections, read_database, transaction
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._simcraft_callback import SimCraftCallback
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, read_evaluation


class World:
    """Stateful queue with two decisions at the same clock and a publication per action."""

    times = (0, .25, .25, 1, 1.75)

    def __init__(self, depth):
        self.depth = depth
        self.events = []
        self.pending_decision = self.listener = None
        self.closed = False

    def add_semantic_listener(self, listener):
        self.listener = listener

    def advance(self, target):
        assert self.pending_decision is None and not self.closed
        index = len(self.events)
        if index >= len(self.times) or self.times[index] > target:
            return boundary(target)
        step = boundary(self.times[index], f"sdk-{id(self)}-{index}")
        self.pending_decision = step.request
        self.pending_decision.observation = {"depth": self.depth}
        return step

    def respond(self, request_id, action):
        assert request_id == self.pending_decision.request_id
        self.pending_decision = None
        self.depth += action["capacity"]
        data = {"count": self.depth}
        at = self.times[len(self.events)]
        self.events.append(data)
        self.listener({"type": "publication", "source": "queue.finished",
                       "stamp": {"time": at}, "value": data})

    def close(self):
        self.closed = True


class CallbackDecisions(unittest.TestCase):
    def setUp(self):
        self.model = queue()
        self.model.BINDING.update(event_sources={"done": "queue.finished"})
        self.model.finish.side_effect = lambda world: {"events": world.events}
        self.worlds = []

        def build(model, contract, initial):
            world = World(initial["depth"])
            self.worlds.append(world)
            return world

        loader = patch("optpilot._simcraft_callback.build_external", side_effect=build)
        loader.start()
        self.addCleanup(loader.stop)

    def callback(self, decide=None):
        adapter = SimCraftCallback(self.model)
        self.addCleanup(adapter.close)
        if decide is not None:
            adapter.synchronous_decision = decide
        return adapter

    @staticmethod
    def choice(request):
        return {"capacity": 1 if request["data"]["depth"] % 3 == 0 else 2}

    def answer(self, adapter, state):
        pending = state["pending"]
        call = {"call_id": "call-" + pending["request_id"], "operation": pending["operation"],
                "request_id": pending["request_id"], "arguments": self.choice(pending)}
        result = adapter.submit(state, call, {"data": pending["data"]}, self.fail)
        self.assertEqual(result["result"], call["arguments"])

    def run_world(self, synchronous):
        requests, events, ordinary = [], [], []
        state = {}

        def decide(request):
            requests.append((request["at"], request["operation"], request["data"]["depth"]))
            answer = self.choice(request)
            request["data"].clear()  # Public input must be detached from the world.
            return answer

        def emit(item):
            at = state.get("clock", 0)
            if item["type"] == "event":
                events.append((at, item["event"], item["data"]))
            else:
                self.assertEqual(item["type"], "operation_requested")
                ordinary.append(item["request_id"])
                decide(dict(deepcopy(item), at=at))

        adapter = self.callback(decide if synchronous else None)
        state = adapter.initialize({"depth": 3}, emit)
        self.assertEqual(len(ordinary), 1)
        while not state["done"]:
            self.answer(adapter, state)
            adapter.advance_exact(state, 2, emit)
        self.assertEqual(len(ordinary), 1 if synchronous else len(World.times))
        if not synchronous:
            self.assertFalse(any("responses" in step for step in state["steps"]))
        self.assertTrue(self.worlds[-1].closed)
        return requests, events, state["events_digest"], state["clock"]

    def test_decisions_same_observations_actions_publications_and_clock_as_individual_requests(self):
        ordinary = self.run_world(False)
        self.assertEqual([at for at, _, _ in ordinary[0]], list(World.times))
        self.assertEqual([item[2]["count"] for item in ordinary[1]], [4, 6, 7, 9, 10])
        self.assertEqual(self.run_world(True), ordinary)

    def checkpoint(self):
        adapter = self.callback(self.choice)
        state = adapter.initialize({"depth": 3}, lambda _: None)
        self.answer(adapter, state)
        adapter.advance_exact(state, .75, lambda _: None)
        self.assertEqual(state["steps"][-1]["responses"], [{"capacity": 2}, {"capacity": 1}])
        self.assertIsNone(state["pending"])
        adapter.close()
        return json.loads(json.dumps(state))

    def test_restart_replays_only_saved_responses_never_republishes_old_events(self):
        state = self.checkpoint()
        decide = Mock(side_effect=self.choice)
        recovered = self.callback(decide)
        emitted = []
        recovered.advance_exact(state, 2, emitted.append)
        decide.assert_not_called()
        self.assertEqual(emitted, [{"type": "operation_requested", **state["pending"]}])
        self.assertEqual(state["pending"]["data"], {"depth": 7})
        self.answer(recovered, state)
        emitted.clear()
        recovered.advance_exact(state, 2, emitted.append)
        self.assertTrue(state["done"])
        self.assertEqual(decide.call_count, 1)
        self.assertEqual([item["data"]["count"] for item in emitted], [9, 10])

    def test_restore_synchronous_history_does_not_require_a_live_handler(self):
        state = self.checkpoint()
        emitted = []
        adapter = self.callback()
        adapter.advance_exact(state, 2, emitted.append)
        self.assertEqual(emitted, [{"type": "operation_requested", **state["pending"]}])
        self.assertEqual(state["pending"]["data"], {"depth": 7})
        self.answer(adapter, state)
        adapter.advance_exact(state, 2, emitted.append)
        self.assertEqual(state["pending"]["data"], {"depth": 9})

    def test_recovery_of_an_ordinary_pending_request_never_calls_new_handler_for_old_steps(self):
        ordinary = self.callback()
        state = ordinary.initialize({"depth": 3}, lambda _: None)
        self.answer(ordinary, state)
        ordinary.advance_exact(state, 2, lambda _: None)
        self.assertEqual(state["clock"], .25)
        saved = deepcopy(state["steps"])
        ordinary.close()
        decide = Mock(side_effect=self.choice)
        adapter = self.callback(decide)
        self.answer(adapter, state)
        self.assertEqual(state["steps"][:-1], saved)
        decide.assert_not_called()
        adapter.advance_exact(state, 2, lambda _: None)
        self.assertTrue(state["done"])
        self.assertEqual(decide.call_count, 3)

    def test_changed_response_object_and_regressing_times_cannot_corrupt_a_checkpoint(self):
        mutable = {}

        def choose(request):
            mutable.update(self.choice(request))
            return mutable

        adapter = self.callback(choose)
        state = adapter.initialize({"depth": 3}, lambda _: None)
        self.answer(adapter, state)
        adapter.advance_exact(state, .75, lambda _: None)
        mutable.clear()
        self.assertEqual(state["steps"][-1]["responses"], [{"capacity": 2}, {"capacity": 1}])
        adapter.close()
        with patch.object(World, "times", (0, .25, .125)):
            state = adapter.initialize({"depth": 3}, lambda _: None)
            self.answer(adapter, state)
            with self.assertRaisesRegex(ValueError, "clock"):
                adapter.advance_exact(state, .75, self.fail)
        self.assertTrue(self.worlds[-1].closed)

    def test_divergent_or_incomplete_response_prefix_fails_closed_without_new_calls(self):
        committed = self.checkpoint()
        for change in ("digest", "missing", "extra", "modified"):
            with self.subTest(change=change):
                state = deepcopy(committed)
                step = state["steps"][-1]
                if change == "digest":
                    step["decision_digest"] = "0" * 64
                elif change == "missing":
                    step["responses"].pop()
                elif change == "extra":
                    step["responses"].append({"capacity": 1})
                else:
                    step["responses"][0]["capacity"] = 1
                decide, emit = Mock(), Mock()
                adapter = self.callback(decide)
                with self.assertRaisesRegex(RuntimeError, "history"):
                    adapter.advance_exact(state, 2, emit)
                decide.assert_not_called()
                emit.assert_not_called()
                self.assertTrue(self.worlds[-1].closed)

    def test_next_event_stays_request_driven_and_invalid_synchronous_reply_is_not_accepted(self):
        handler = Mock(return_value={"capacity": 0})
        adapter = self.callback(handler)
        state = adapter.initialize({"depth": 3}, lambda _: None)
        self.answer(adapter, state)
        saved = deepcopy(state)
        # A next-event advance first flushes the publication at t=0.
        adapter.advance(state, {"next_event": True}, lambda _: None)
        handler.assert_not_called()
        with self.assertRaises(ValidationError):
            adapter.advance_exact(saved, 2, self.fail)
        self.assertTrue(self.worlds[-1].closed)
        self.assertEqual(handler.call_count, 1)

    def test_synchronous_timeout_applies_only_to_explicit_open_and_advance(self):
        obj = object.__new__(BatchMeasurementCoordinator)
        obj.store = "unused"
        for method in ("open", "advance", "describe", "poll"):
            for active in (False, True):
                with self.subTest(method=method, active=active):
                    obj.host, obj.transport = SimpleNamespace(), Mock()
                    if active:
                        obj.host._simcraft_decisions = self.choice
                    with patch("optpilot._batch_measurements.lookup_request",
                               return_value={"method": method, "terminal": None}):
                        obj.dispatch("journal")
                    timeout = 900 if active and method in ("open", "advance") else 5
                    obj.transport.submit.assert_called_once_with("journal", timeout=timeout)
                    obj.transport.submit.return_value.result.assert_called_once_with(timeout + 1)


class ScopedMeasurements(unittest.TestCase):
    def setUp(self):
        self.fx = measurements.EvaluationMeasurementTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.store = self.fx.store

    def launch(self, run, scoped):
        fx = self.fx
        runtime = measurements.document("RuntimeSettings", {"backends": {}, "participants": {}})
        allocate_evaluation(self.store, fx.evaluation, runtime, run_id=run, at=1)
        resolution = {"measurement_submission_scope": "procedure-v1"} if scoped else {}
        admit_evaluation(self.store, run, resolution=resolution, at=2)
        actor = read_evaluation(self.store, run)["procedure_run_id"]
        candidate = admit_candidate(self.store, run, "participant", fx.candidate, fx.task, at=3)["id"]
        fx.fixture.open(connection=run, system="system-" + run, run=run)
        return actor, fx.request(candidate_run_id=candidate, connection_id=run)

    def admit(self, run, actor, request):
        journal = self.fx.journal(request, run=run, actor=actor)
        return admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=6)

    def test_procedure_local_ids_deduplicate_retries_and_allow_another_run(self):
        ids = set()
        for run in ("first", "second"):
            actor, request = self.launch(run, True)
            result = self.admit(run, actor, request)
            self.assertEqual(self.admit(run, actor, request), result)
            self.assertEqual(result["submission"]["request"], request)
            self.assertEqual(result["submission"]["actor_run_id"], actor)
            key = measurement_submission_key({"measurement_submission_scope": "procedure-v1"},
                                              actor, request["submission_id"])
            with read_database(self.store) as db:
                stored = db.execute("SELECT submission_id FROM evaluation_measurements WHERE measurement_id=?",
                                    (result["measurement_id"],)).fetchone()[0]
            self.assertEqual(stored, key)
            self.assertNotEqual(key, request["submission_id"])
            with self.assertRaises(MeasurementSubmissionConflict):
                self.admit(run, actor, dict(request, purpose="trial"))
            self.assertEqual(read_measurement(self.store, result["measurement_id"]), result)
            ids.add(result["measurement_id"])
        self.assertEqual(len(ids), 2)

    def test_default_global_identity_and_conflict_remain_unchanged(self):
        original = self.fx.admit()
        actor, request = self.launch("other", False)
        self.assertEqual(measurement_submission_key({}, actor, request["submission_id"]), request["submission_id"])
        with self.assertRaises(MeasurementSubmissionConflict):
            self.admit("other", actor, request)
        self.assertEqual(self.fx.admit(), original)

    def test_procedure_local_read_rejects_an_unrelated_storage_key(self):
        actor, request = self.launch("local", True)
        result = self.admit("local", actor, request)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET submission_id=? WHERE measurement_id=?",
                       (request["submission_id"], result["measurement_id"]))
        with self.assertRaisesRegex(ValueError, "submission identity integrity failure"):
            read_measurement(self.store, result["measurement_id"])

    def test_public_submission_id_can_be_matched_to_the_original_service_request(self):
        actor, request = self.launch("local", True)
        result = self.admit("local", actor, request)
        self.assertEqual(result["submission_id"], request["submission_id"])
        self.assertEqual(read_measurement(self.store, result["measurement_id"])["submission_id"],
                         request["submission_id"])

    def test_runner_admission_preserves_default_scope_and_reuses_the_original_namespace(self):
        class Provider:
            def describe(self):
                return {}

            def binding(self, store):
                return {}

            def decide(self, request):
                raise AssertionError("No worker should run in the admission test")

        provider = Provider()
        runtime = measurements.document("RuntimeSettings", {"backends": {}, "participants": {}})
        with ExitStack() as stack, evaluation_connections(self.store):
            # Exercise real launch, resolution, ledger admission and recovery, stopping
            # at the provider boundary without starting any host or any simulation.
            for name in ("require_interaction_support", "CallbackAdapterHost", "CandidateExecutionManager",
                         "InteractionCoordinator", "InteractionProcedureServices", "CandidateServiceGateway",
                         "ProcedureServiceGateway", "InteractionEvaluationRunner._ensure_procedure"):
                stack.enter_context(patch("optpilot._interaction_runner." + name))
            for name in ("resolve_callback_host", "candidate_service_resolution", "procedure_service_resolution"):
                stack.enter_context(patch("optpilot._interaction_runner." + name, return_value={}))

            def start(run, **options):
                InteractionEvaluationRunner(self.store, self.fx.evaluation, runtime, state_dir=self.store,
                    candidate_backend=provider, procedure_backend=provider, function_backend=provider,
                    initialization_schema=None, run_id=run, **options)
                return read_evaluation(self.store, run)["resolution"]

            original = start("legacy")
            self.assertNotIn("measurement_submission_scope", original)
            self.assertEqual(start("legacy"), original)
            with self.assertRaisesRegex(ValueError, "scope"):
                start("legacy", procedure_local_submissions=True)
            with self.assertRaisesRegex(ValueError, "boolean"):
                start("invalid", procedure_local_submissions="false")
            scoped = start("explicit", procedure_local_submissions=True)
            self.assertEqual(scoped["measurement_submission_scope"], "procedure-v1")
            self.assertEqual(start("explicit"), scoped)
            synchronous = start("sync", simcraft_decisions=provider.decide)
            self.assertEqual(synchronous["measurement_submission_scope"], "procedure-v1")
            with self.assertRaisesRegex(ValueError, "dedicated"):
                start("wrong-owner", simcraft_decisions=Provider().decide)


class ScopedConnections(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "project"
        with database(self.store) as db, transaction(db):
            db.execute("CREATE TABLE test_values (n INTEGER)")

    def assertClosed(self, db):
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")

    def test_rollback_on_return_and_exception_and_restore_row_factory(self):
        with evaluation_connections(self.store):
            with database(self.store) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO test_values VALUES (1)")
                writer.row_factory = None
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with database(self.store) as again:
                    self.assertIs(again, writer)
                    self.assertFalse(again.in_transaction)
                    self.assertIs(again.row_factory, sqlite3.Row)
                    again.execute("BEGIN IMMEDIATE")
                    again.execute("INSERT INTO test_values VALUES (2)")
                    raise RuntimeError("abort")
            with database(self.store) as reused, transaction(reused):
                self.assertIs(reused, writer)
                reused.execute("INSERT INTO test_values VALUES (3)")
        self.assertClosed(writer)
        with read_database(self.store) as reader:
            self.assertEqual([row["n"] for row in reader.execute("SELECT * FROM test_values")], [3])

    def test_independent_handles_and_snapshot_refresh_after_committed_writes(self):
        with evaluation_connections(self.store):
            with read_database(self.store) as reader:
                self.assertIsNone(reader.execute("SELECT * FROM test_values").fetchone())
                with database(self.store) as writer, transaction(writer):
                    writer.execute("INSERT INTO test_values VALUES (7)")
                with read_database(self.store) as second:
                    self.assertIsNot(reader, second)
                    self.assertEqual(second.execute("SELECT * FROM test_values").fetchone()["n"], 7)
                self.assertIsNone(reader.execute("SELECT * FROM test_values").fetchone())
            with read_database(self.store) as reused:
                self.assertIs(reused, reader)
                self.assertEqual(reused.execute("SELECT * FROM test_values").fetchone()["n"], 7)
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                    reused.execute("INSERT INTO test_values VALUES (0)")
        for db in (reader, second, writer):
            self.assertClosed(db)

    def test_default_close_other_workspace_thread_and_scope_cleanup(self):
        with database(self.store) as normal:
            pass
        self.assertClosed(normal)
        with read_database(self.store) as normal_read:
            pass
        self.assertClosed(normal_read)

        def thread_check():
            with database(self.store) as foreign:
                pass
            self.assertClosed(foreign)

        with self.assertRaisesRegex(ValueError, "outer"):
            with evaluation_connections(self.store):
                with self.assertRaisesRegex(RuntimeError, "nest"):
                    with evaluation_connections(self.store):
                        self.fail("Nested scope must not run")
                with database(self.store.parent / "other") as other:
                    pass
                self.assertClosed(other)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(thread_check).result()
                with database(self.store) as main:
                    pass
                raise ValueError("outer")
        self.assertClosed(main)
        thread_check()
