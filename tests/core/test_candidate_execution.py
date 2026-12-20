"""Core Candidate execution recovery with explicit provider doubles, not isolation."""

from copy import deepcopy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_evaluation_measurements as fixtures
from optpilot._candidate_execution import CandidateExecutionManager
from optpilot._candidate_channel_store import ChannelStore
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot._docker_execution_journal import Journal
from optpilot._evaluation_budget_reservations import BudgetAdmissionRejected, find_budget_reservation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_lifecycle import begin_candidate_close, evaluation_close_blockers
from optpilot._evaluation_measurements import admit_measurement, read_measurement
from optpilot._evaluation_program_messages import append_program_message, read_program_messages
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend, candidate_replay_id
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation, read_actor, read_evaluation
from optpilot.definition_store import read_definition


class ProviderDouble:
    def __init__(self, binding):
        self.fixed_binding = deepcopy(binding)
        self.fixed_binding["config"] = {"max_messages": 1000}
        self.jobs, self.outputs, self.delivered = {}, [], []
        self.preparations, self.submissions, self.inspections = 0, 0, 0
        self.ready, self.lost, self.stop = True, False, False

    def binding(self, store):
        return deepcopy(self.fixed_binding)

    def describe(self):
        return {"backend_id": "explicit-test-provider", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}}

    def open(self, config, credentials):
        return self.describe()

    def prepare(self, value, limits):
        self.preparations += 1
        return {"ready": self.ready, "issues": [] if self.ready else ["missing provider"], "versions": [], "estimates": {},
                **({"request": deepcopy(value)} if self.ready else {})}

    def submit(self, submission_id, request):
        self.submissions += 1
        old = self.jobs.setdefault(submission_id, deepcopy(request))
        if old != request:
            raise ValueError("changed original request")
        if self.lost:
            self.lost = False
            raise OSError("actual test-double receipt loss after native admission")
        return self.inspect(submission_id)

    def inspect(self, submission_id, backend_execution_id=None):
        self.inspections += 1
        if submission_id not in self.jobs:
            raise ValueError("unknown original")
        return {"backend_execution_id": "native:" + submission_id, "status": "succeeded" if self.stop else "running",
                "uncertainty": False, "native": None}

    def submission_result(self, submission_id):
        if self.jobs[submission_id] == "cancelled-before-native":
            return {"status": "available", "value": {"cancelled": True}, "usage": [], "issues": []}
        return {"status": "available" if self.stop else "pending", "usage": [], "issues": [],
                **({"value": {"exit_code": 0}} if self.stop else {})}

    def cancel_submission(self, submission_id, request):
        if submission_id not in self.jobs:
            self.jobs[submission_id] = "cancelled-before-native"
            return {"status": "cancelled", "uncertainty": False, "native": {"proof": "not dispatched"}}
        self.stop = True
        return self.inspect(submission_id)

    def deliver_input(self, submission_id, envelope):
        self.delivered.append(deepcopy(envelope))
        return {"message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "sent"}

    def poll_output(self, submission_id, *, after_sequence, limit):
        return deepcopy([value for value in self.outputs if value["sequence"] > after_sequence][:limit])

    def replay_input(self, submission_id, envelope, *, replay_id):
        return {"replay_id": replay_id, "message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "sent"}


class CandidateExecutionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationMeasurementTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        definition = deepcopy(self.f.candidate_doc)
        definition["spec"]["implementations"][0]["bindings"] = {
            "program": {"kind": "program", "decisions": ["choose"], "program": self.f.fixture.program, "options": None}}
        self.candidate = self.f.save(definition, "managed-program-candidate")
        evaluation = deepcopy(self.f.evaluation_doc)
        evaluation["spec"]["participants"] = {"participant": self.candidate}
        self.evaluation = self.f.save(evaluation, "managed-program-evaluation")
        self.backend = ProviderDouble({"adapter": self.f.fixture.program, "config": None, "credentials": {}})
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": self.backend.binding(self.store)},
            "participants": {"participant": {"candidate": "candidate"}}})
        self.run = allocate_evaluation(self.store, self.evaluation, runtime, run_id="program-execution-run", at=1)["id"]
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        admit_evaluation(self.store, self.run, resolution={}, at=2)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.params = {"participant": "participant", "candidate": self.candidate, "task": self.f.task}
        self.journal = accept_request(self.store, channel="service", scope_id=self.procedure, actor_run_id=self.procedure,
            evaluation_run_id=self.run, request_id="start-original", method="start_candidate", params=self.params, at=3)["journal_id"]

    def start(self):
        self.candidate_run = self.manager.start_candidate(self.journal, self.params)
        self.actor = self.candidate_run["bindings"]["program"]
        return self.manager.ensure(self.actor)

    def metered_run(self):
        class MeteredProvider(ProviderDouble):
            reject_limited = False
            meter_ready = False

            def describe(self):
                description = super().describe()
                description["meters"][EXECUTION_COUNT_METER] = {"unit": "executions", "enforcement": ["hard", "admission"]}
                return description

            def prepare(self, value, limits):
                result = super().prepare(value, limits)
                result["estimates"] = {EXECUTION_COUNT_METER: 1}
                if limits:
                    if self.reject_limited:
                        return {"ready": False, "issues": ["limited preparation denied"], "versions": [],
                                "estimates": result["estimates"]}
                    result["request"] = {"input": value, "limits": limits}
                return result

            def budget_usage(self, submission, native):
                if self.jobs.get(submission) == "cancelled-before-native":
                    return []
                if self.stop and self.meter_ready:
                    return [{"cost_id": "candidate-meter:" + native, "meter": EXECUTION_COUNT_METER, "amount": 1, "record_ids": []}]
                return None

        self.backend = MeteredProvider(self.backend.binding(self.store))
        evaluation = read_definition(self.store, self.evaluation)["document"]
        evaluation["spec"]["budget"]["limits"] = [{"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": mode}
                                                       for mode in ("hard", "admission")]
        ref = self.f.save(evaluation, "counted-program-evaluation")
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": self.backend.binding(self.store)},
            "participants": {"participant": {"candidate": "candidate"}}})
        self.run = allocate_evaluation(self.store, ref, runtime, run_id="counted-program-run", at=1)["id"]
        admit_evaluation(self.store, self.run, resolution={}, at=2)
        self.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        self.journal = self.start_journal("counted-start")

    def start_journal(self, request_id):
        return accept_request(self.store, channel="service", scope_id=self.procedure, actor_run_id=self.procedure,
            evaluation_run_id=self.run, request_id=request_id, method="start_candidate", params=self.params, at=3)["journal_id"]

    def test_counted_start_recovers_unstaged_intent_then_settles_late_meter_once(self):
        self.metered_run()
        with patch.object(self.manager, "_stage", side_effect=OSError("interrupted before stage")):
            with self.assertRaisesRegex(OSError, "interrupted before stage"):
                self.start()
        self.assertEqual(self.backend.submissions, 0)
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        execution = self.start()
        hold = find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])
        self.assertEqual(hold["execution_id"], execution["execution_id"])
        self.assertEqual(len(self.backend.jobs), 1)
        self.assertEqual({item["enforcement"] for item in execution["request"]["limits"]}, {"hard", "admission"})
        second = self.start_journal("over-capacity")
        with self.assertRaises(BudgetAdmissionRejected):
            self.manager.start_candidate(second, self.params)
        self.assertEqual(self.counts(), (1, 2))
        self.backend.stop = True
        self.manager.observe(self.actor)
        self.assertIsNone(find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])["closed_at"])
        self.backend.meter_ready = True
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        final = self.manager.observe(self.actor)
        self.assertEqual(len(self.backend.jobs), 1)
        self.assertEqual(self.manager.observe(self.actor), final)
        self.assertEqual(usage_total(self.store, self.run, EXECUTION_COUNT_METER)["amount"], 1)
        self.assertIsNotNone(find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])["closed_at"])
        with self.assertRaises(BudgetAdmissionRejected):
            self.manager.start_candidate(second, self.params)

    def test_counted_preparation_rejection_replays_original_without_execution(self):
        self.metered_run()
        self.backend.reject_limited = True
        with self.assertRaises(BudgetAdmissionRejected):
            self.start()
        self.assertEqual(self.backend.jobs, {})
        with database(self.store) as db:
            actor = db.execute("SELECT run_id FROM evaluation_actors WHERE evaluation_run_id=? AND role='candidate'", (self.run,)).fetchone()[0]
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        self.backend.reject_limited = False
        with self.assertRaises(BudgetAdmissionRejected):
            self.start()
        self.assertEqual(self.manager.observe(actor, cancel=True)["state"]["status"], "rejected")
        self.assertEqual(self.manager.receive(actor), [])
        self.assertEqual(self.backend.jobs, {})
        second = self.manager.start_candidate(self.start_journal("different-use"), self.params)
        self.assertNotEqual(second["bindings"]["program"], actor)
        self.assertEqual(len(self.backend.jobs), 1)

    def counts(self):
        with database(self.store) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table} WHERE evaluation_run_id=?", (self.run,)).fetchone()[0]
                         for table in ("evaluation_candidate_runs", "evaluation_actors"))

    def native_candidate(self, backend_class=CandidateDockerBackend):
        """Admit a real provider journal, with native admission supplied by the test."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        backend = backend_class(Path(temporary.name) / "backend", resource_store=self.store,
                                image_id="sha256:" + "1" * 64)
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": backend.binding(self.store)},
            "participants": {"participant": {"candidate": "candidate"}}})
        run = allocate_evaluation(self.store, self.evaluation, runtime, run_id="native-observation-run", at=1)["id"]
        admit_evaluation(self.store, run, resolution={}, at=2)
        procedure = read_evaluation(self.store, run)["procedure_run_id"]
        journal = accept_request(self.store, channel="service", scope_id=procedure, actor_run_id=procedure,
            evaluation_run_id=run, request_id="start", method="start_candidate", params=self.params, at=3)["journal_id"]
        manager = CandidateExecutionManager(self.store, run, backend=backend)
        with patch.object(backend, "_connect", return_value={}), patch.object(manager, "ensure", side_effect=OSError("before submit")):
            with self.assertRaisesRegex(OSError, "before submit"):
                manager.start_candidate(journal, self.params)
        with database(self.store) as db:
            actor_id = db.execute("SELECT run_id FROM evaluation_actors WHERE evaluation_run_id=? AND role='candidate'", (run,)).fetchone()[0]
        actor = read_actor(self.store, actor_id)
        with patch.object(backend, "_connect", return_value={}):
            request = backend.prepare(manager._input(actor["resolution"], actor_id), [])["request"]
        submission = "candidate-program:" + actor_id
        backend.journal.admit(submission, request, {"name": backend._name(submission), "container_id": "a" * 64,
            "phase": "start_intent", "engine_started_at": None, "result": None,
            "status": {"status": "running", "uncertainty": False, "native": None}})
        native = {"Id": "a" * 64, "State": {"Status": "running"}, "Created": "2026-01-01T00:00:00Z"}
        return backend, manager, actor_id, native

    @staticmethod
    def terminal_guardian():
        return {"status": "succeeded", "uncertainty": False, "ended_at": 1767225601,
                "sandbox_empty": True, "result": {"exit_code": 0, "stderr": "", "stderr_bytes": 0,
                "stderr_truncated": False, "protocol_error": None, "cancelled": False}}

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_builtin_observation_avoids_duplicate_inspect_but_each_ensure_still_observes(self):
        backend, manager, actor, native = self.native_candidate()
        with patch.object(backend, "_connect", return_value={}), \
             patch.object(backend, "_inspect_container", return_value=native) as inspect, \
             patch.object(backend, "_rpc", return_value={"status": "running", "uncertainty": False}) as rpc, \
             patch.object(backend, "_command") as command, \
             patch.object(backend, "submission_result", wraps=backend.submission_result) as fresh:
            first = manager.ensure(actor)
            self.assertEqual((inspect.call_count, rpc.call_count), (1, 1))
            second = manager.ensure(actor)
            self.assertEqual((inspect.call_count, rpc.call_count), (2, 2))
            self.assertEqual(first["execution_id"], second["execution_id"])
            self.assertEqual(second["result"]["status"], "pending")
            fresh.assert_not_called()
            command.assert_not_called()

    def combined_candidate(self):
        with patch.dict(os.environ, {"OPTPILOT_CANDIDATE_COMBINED_READS": "1"}):
            backend, manager, actor, native = self.native_candidate()
        submission = "candidate-program:" + actor
        with backend.journal.lock(submission):
            job = backend.journal.read(submission)
            job["engine_started_at"] = "2026-01-01T00:00:00Z"
            backend.journal.save(submission, job)
        return backend, manager, actor, native, submission

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_combined_running_read_retains_provider_and_core_watermarks_independently(self):
        from optpilot._interaction_coordinator import InteractionCoordinator

        backend, manager, actor, native, submission = self.combined_candidate()
        running = {"status": "running", "uncertainty": False}
        outputs = self.output_messages(3)
        environment = next(iter(self.f.evaluation_doc["spec"]["environments"].values()))
        host = SimpleNamespace(provider_id="scripted", deployment={})
        transport = SimpleNamespace(environment_version=environment, binding={"provider_id": "scripted", "deployment": {}})
        coordinator = InteractionCoordinator(self.store, manager.run_id, environment_version=environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=manager)
        with patch.object(backend, "_connect"), \
             patch.object(backend, "_inspect_container", return_value=native) as inspect, \
             patch.object(backend, "_rpc", return_value=running) as rpc, \
             patch.object(backend, "_command") as command:
            first = manager.ensure(actor)
            # The provider committed one frame before the Core process stopped.
            backend.channel.save(submission, "inbound", outputs[0])
            rpc.reset_mock()
            inspect.reset_mock()
            rpc.return_value = {"state": running, "page": outputs[1:]}
            with patch.object(manager, "receive", side_effect=AssertionError("duplicate native receive")), \
                 patch.object(coordinator, "progress_service", return_value=True) as progress, \
                 patch.object(coordinator, "deliver"), \
                 patch.object(coordinator, "revoke_notices"), \
                 patch.object(coordinator, "end_notices"):
                coordinator.tick_channels()
            execution = read_execution(self.store, first["execution_id"])
            self.assertEqual([call.args for call in progress.call_args_list], [(actor, frame["message_id"]) for frame in outputs])
            self.assertEqual(execution["result"]["status"], "pending")
            inspect.assert_called_once()
            rpc.assert_called_once()
            self.assertEqual(rpc.call_args.args[1:], ("inspect_poll", {"after_sequence": 1, "limit": 100}))
            self.assertEqual(backend.channel.last_output(submission), 3)
            self.assertEqual([item["envelope"] for item in read_program_messages(self.store, actor, direction="inbound")], outputs)
            command.assert_not_called()
            with patch.dict(os.environ, {"OPTPILOT_CANDIDATE_COMBINED_READS": "0"}):
                disabled = CandidateExecutionManager(self.store, manager.run_id, backend=backend)
            with patch.object(backend, "_inspect_and_poll", side_effect=AssertionError("disabled")):
                self.assertIsNone(disabled.try_combined_read(actor))

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_combined_response_loss_keeps_uncertainty_and_original_recovery(self):
        backend, manager, actor, native, _ = self.combined_candidate()
        running = {"status": "running", "uncertainty": False}
        with patch.object(backend, "_connect"), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", return_value=running) as rpc, \
             patch.object(backend, "_command") as command:
            first = manager.ensure(actor)
            rpc.reset_mock()
            rpc.side_effect = [OSError("lost combined response"), running]
            execution, acquired = manager.try_combined_read(actor)
            self.assertFalse(acquired)
            self.assertTrue(execution["state"]["uncertainty"])
            self.assertEqual(execution["result"]["status"], "pending")
            self.assertEqual([call.args[1] for call in rpc.call_args_list], ["inspect_poll", "inspect"])
            self.assertIsNone(manager.try_combined_read(actor))
            rpc.side_effect = None
            recovered = manager.ensure(actor)
            self.assertEqual(recovered["execution_id"], first["execution_id"])
            self.assertFalse(recovered["state"]["uncertainty"])
            command.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_combined_terminal_observation_requires_independent_empty_page_and_resumes_interruptions(self):
        backend, manager, actor, native, submission = self.combined_candidate()
        running = {"status": "running", "uncertainty": False}
        terminal = self.terminal_guardian()
        outputs = self.output_messages(201)
        with patch.object(backend, "_connect"), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", return_value=running) as rpc, \
             patch.object(backend, "_command") as command:
            first = manager.ensure(actor)
            def observation(job, method, params=None):
                if method == "inspect_poll":
                    return {"state": terminal, "page": None}
                if method == "inspect":
                    return terminal
                self.assertEqual(method, "poll")
                if params["after_sequence"] >= 100 and fail[0]:
                    raise OSError("interrupted terminal drain")
                return [value for value in outputs if value["sequence"] > params["after_sequence"]][:params["limit"]]
            fail = [True]
            rpc.side_effect = observation
            execution, acquired = manager.try_combined_read(actor)
            self.assertFalse(acquired)
            self.assertEqual(execution["state"]["status"], "succeeded")
            self.assertEqual(execution["result"]["status"], "pending")
            self.assertEqual(backend.channel.last_output(submission), 100)
            self.assertEqual(len(read_program_messages(self.store, actor, direction="inbound", limit=1000)), 100)
            fail[0] = False
            rpc.reset_mock()
            recovered = manager.ensure(actor)
            self.assertEqual(recovered["execution_id"], first["execution_id"])
            self.assertEqual(recovered["result"]["status"], "available")
            self.assertEqual([call.args[2]["after_sequence"] for call in rpc.call_args_list if call.args[1] == "poll"], [100, 200, 201])
            self.assertEqual([item["envelope"] for item in read_program_messages(self.store, actor, direction="inbound", limit=1000)], outputs)
            command.assert_not_called()

    def test_combined_read_does_not_call_custom_provider_even_if_enabled(self):
        with patch.dict(os.environ, {"OPTPILOT_CANDIDATE_COMBINED_READS": "1"}):
            manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        self.assertIsNone(manager.try_combined_read("unallocated"))

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_builtin_journal_advancing_between_state_and_result_uses_fresh_path(self):
        backend, manager, actor, native = self.native_candidate()
        observed_result = backend._observed_result

        def intervening_observation(submission, state):
            backend.inspect(submission)  # Another legal observation wins the journal lock first.
            return observed_result(submission, state)

        with patch.object(backend, "_connect", return_value={}), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", side_effect=[{"status": "running", "uncertainty": False},
                 self.terminal_guardian(), self.terminal_guardian()]) as rpc, \
             patch.object(backend, "_observed_result", side_effect=intervening_observation), \
             patch.object(backend, "submission_result", wraps=backend.submission_result) as fresh, \
             patch.object(backend, "poll_output") as poll, patch.object(backend, "_command") as command:
            execution = manager.ensure(actor)
            self.assertEqual(rpc.call_count, 3)
            fresh.assert_called_once_with(execution["submission_id"])
            self.assertEqual(execution["state"]["status"], "running")
            self.assertEqual(execution["result"]["status"], "pending")
            self.assertNotIn("value", execution["result"])
            poll.assert_not_called()
            command.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_builtin_lost_guardian_response_falls_back_and_recovers_original_execution(self):
        backend, manager, actor, native = self.native_candidate()
        with patch.object(backend, "_connect", return_value={}), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", side_effect=OSError("lost guardian response")) as rpc, \
             patch.object(backend, "submission_result", wraps=backend.submission_result) as fresh, \
             patch.object(backend, "_command") as command:
            pending = manager.ensure(actor)
            self.assertTrue(pending["state"]["uncertainty"])
            self.assertEqual(pending["result"]["status"], "pending")
            self.assertEqual(rpc.call_count, 2)
            fresh.assert_called_once()
            rpc.side_effect = None
            rpc.return_value = {"status": "running", "uncertainty": False}
            recovered = CandidateExecutionManager(self.store, manager.run_id, backend=backend).ensure(actor)
            self.assertFalse(recovered["state"]["uncertainty"])
            self.assertEqual(recovered["execution_id"], pending["execution_id"])
            self.assertEqual(rpc.call_count, 3)
            self.assertEqual(fresh.call_count, 1)
            command.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_builtin_terminal_observation_still_drains_and_recovers_without_submit(self):
        backend, manager, actor, native = self.native_candidate()
        outputs = self.output_messages(205)

        def interrupted(submission, *, after_sequence, limit):
            if after_sequence >= 100:
                raise OSError("lost terminal page")
            return [value for value in outputs if value["sequence"] > after_sequence][:limit]

        with patch.object(backend, "_connect", return_value={}), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", return_value=self.terminal_guardian()) as rpc, \
             patch.object(backend, "poll_output", side_effect=interrupted) as poll, \
             patch.object(backend, "submit", wraps=backend.submit) as submit, \
             patch.object(backend, "submission_result", wraps=backend.submission_result) as fresh, \
             patch.object(backend, "_command") as command:
            pending = manager.ensure(actor)
            self.assertEqual(pending["state"]["status"], "succeeded")
            self.assertEqual(pending["result"]["status"], "pending")
            self.assertEqual([call.kwargs["after_sequence"] for call in poll.call_args_list], [0, 100])
            poll.reset_mock()
            poll.side_effect = lambda submission, *, after_sequence, limit: [value for value in outputs if value["sequence"] > after_sequence][:limit]
            reopened = CandidateExecutionManager(self.store, manager.run_id, backend=backend)
            recovered = reopened.ensure(actor)
            self.assertEqual(recovered["result"]["status"], "available")
            self.assertEqual(recovered["execution_id"], pending["execution_id"])
            self.assertEqual([call.kwargs["after_sequence"] for call in poll.call_args_list], [100, 200, 205])
            self.assertEqual(len(read_program_messages(self.store, actor, direction="inbound", limit=1000)), 205)
            self.assertEqual(reopened.ensure(actor)["result"], recovered["result"])
            self.assertEqual((submit.call_count, rpc.call_count), (1, 2))
            fresh.assert_not_called()
            command.assert_not_called()

    def test_custom_provider_keeps_its_original_result_acquisition(self):
        self.backend._observed_result = Mock(side_effect=AssertionError("private builtin path"))
        with patch.object(self.backend, "submission_result", wraps=self.backend.submission_result) as fresh:
            self.start()
            self.assertEqual(fresh.call_count, 2)
        self.backend._observed_result.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_candidate_backend_subclass_keeps_its_result_acquisition(self):
        class CustomCandidateBackend(CandidateDockerBackend):
            def _observed_result(self, submission_id, state):
                raise AssertionError("custom subclass must keep fresh acquisition")

        backend, manager, actor, native = self.native_candidate(CustomCandidateBackend)
        with patch.object(backend, "_connect", return_value={}), \
             patch.object(backend, "_inspect_container", return_value=native), \
             patch.object(backend, "_rpc", return_value={"status": "running", "uncertainty": False}) as rpc, \
             patch.object(backend, "submission_result", wraps=backend.submission_result) as fresh, \
             patch.object(backend, "_command") as command:
            manager.ensure(actor)
            self.assertEqual(rpc.call_count, 2)
            fresh.assert_called_once()
            command.assert_not_called()

    def test_preflight_failure_or_binding_mismatch_allocates_no_candidate_or_execution(self):
        self.backend.ready = False
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.manager.start_candidate(self.journal, self.params)
        self.assertEqual(self.counts(), (0, 1))
        self.assertEqual(self.backend.submissions, 0)
        self.backend.ready = True
        self.backend.fixed_binding["config"] = {"changed": True}
        with self.assertRaisesRegex(ValueError, "RuntimeSettings"):
            self.manager.start_candidate(self.journal, self.params)
        self.assertEqual(self.counts(), (0, 1))

    def test_real_actor_start_and_execution_provenance_commit_before_submit(self):
        original = self.backend.submit

        def assert_committed(identity, request):
            with database(self.store) as db:
                row = db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id=?", (identity,)).fetchone()
                self.assertIsNotNone(row)
            saved = read_execution(self.store, row[0])
            actor = saved["input"]["start"]["payload"]["program_run_id"]
            self.assertEqual(read_program_messages(self.store, actor, direction="outbound")[0]["envelope"], saved["input"]["start"])
            self.assertEqual(saved["cause_journal_id"], self.journal)
            self.assertIn({"kind": "program_run", "id": actor}, saved["links"])
            return original(identity, request)

        self.backend.submit = assert_committed
        execution = self.start()
        actor = read_actor(self.store, self.actor)
        self.assertEqual(actor["resolution"]["sdk"], execution["input"]["sdk"])
        self.assertEqual(actor["state"]["execution_ids"], [execution["execution_id"]])
        self.assertEqual(actor["state"]["status"], "running")

    def test_response_loss_reopens_original_execution_and_native_identity(self):
        self.backend.lost = True
        with self.assertRaises(OSError):
            self.manager.start_candidate(self.journal, self.params)
        self.assertEqual(len(self.backend.jobs), 1)
        self.manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        execution = self.start()
        self.assertEqual(len(self.backend.jobs), 1)
        self.assertEqual(execution["state"]["status"], "running")
        self.assertEqual(self.counts(), (1, 2))
        self.assertEqual(len(read_program_messages(self.store, self.actor, direction="outbound")), 1)

    def test_terminal_execution_can_be_read_offline_without_submit_or_prepare(self):
        execution = self.start()
        self.backend.stop = True
        terminal = self.manager.observe(self.actor)
        submissions, preparations = self.backend.submissions, self.backend.preparations
        manager = CandidateExecutionManager(self.store, self.run, backend=None)
        self.assertEqual(manager.ensure(self.actor)["execution_id"], execution["execution_id"])
        self.assertEqual(manager.observe(self.actor)["result"], terminal["result"])
        self.assertEqual((self.backend.submissions, self.backend.preparations), (submissions, preparations))

    def test_core_commit_before_provider_submit_can_cancel_without_native_launch(self):
        with patch.object(self.backend, "submit", side_effect=OSError("before dispatch")):
            with self.assertRaises(OSError):
                self.manager.start_candidate(self.journal, self.params)
        with database(self.store) as db:
            self.actor = db.execute("SELECT run_id FROM evaluation_actors WHERE evaluation_run_id=? AND role='candidate'", (self.run,)).fetchone()[0]
        execution = self.manager.observe(self.actor, cancel=True)
        self.assertEqual((execution["state"]["status"], execution["state"]["uncertainty"]), ("cancelled", False))
        self.assertIsNone(execution["backend_execution_id"])
        self.assertEqual(execution["result"]["status"], "available")
        self.assertEqual(self.backend.submissions, 0)
        self.manager.ensure(self.actor)
        self.assertEqual(self.backend.submissions, 0)

    def test_actor_admission_before_execution_can_close_without_start_delivery(self):
        with patch.object(self.manager, "ensure", side_effect=OSError("crash after actor admission")):
            with self.assertRaises(OSError):
                self.manager.start_candidate(self.journal, self.params)
        with database(self.store) as db:
            actor = db.execute("SELECT * FROM evaluation_actors WHERE evaluation_run_id=? AND role='candidate'", (self.run,)).fetchone()
            self.actor = actor["run_id"]
            candidate_run = actor["candidate_run_id"]
        begin_candidate_close(self.store, candidate_run)
        execution = self.manager.observe(self.actor, cancel=True)
        self.assertEqual(execution["state"]["status"], "cancelled")
        self.assertIsNone(execution["backend_execution_id"])
        self.assertEqual(self.backend.submissions, 0)
        self.assertEqual(read_program_messages(self.store, self.actor, direction="outbound"), [])
        self.assertIsNotNone(read_actor(self.store, self.actor)["activity_ended_at"])

    @unittest.skipUnless(os.name == "posix", "Real provider journal currently requires POSIX")
    def test_manager_receive_after_no_start_close_uses_real_provider_tombstone(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        backend = CandidateDockerBackend(Path(temporary.name) / "backend", resource_store=self.store,
                                         image_id="sha256:" + "1" * 64)
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": backend.binding(self.store)},
            "participants": {"participant": {"candidate": "candidate"}}})
        run_id = allocate_evaluation(self.store, self.evaluation, runtime, run_id="provider-tombstone-run", at=1)["id"]
        admit_evaluation(self.store, run_id, resolution={}, at=2)
        procedure = read_evaluation(self.store, run_id)["procedure_run_id"]
        journal = accept_request(self.store, channel="service", scope_id=procedure, actor_run_id=procedure,
            evaluation_run_id=run_id, request_id="start", method="start_candidate", params=self.params, at=3)["journal_id"]
        manager = CandidateExecutionManager(self.store, run_id, backend=backend)
        with patch.object(backend, "_connect", return_value={}), patch.object(manager, "ensure", side_effect=OSError):
            with self.assertRaises(OSError):
                manager.start_candidate(journal, self.params)
        with database(self.store) as db:
            actor = db.execute("SELECT * FROM evaluation_actors WHERE evaluation_run_id=? AND role='candidate'", (run_id,)).fetchone()
        begin_candidate_close(self.store, actor["candidate_run_id"])
        with patch.object(backend, "_connect", return_value={}), patch.object(backend, "_command") as command:
            execution = manager.observe(actor["run_id"], cancel=True)
            command.assert_not_called()
        self.assertIsNone(execution["backend_execution_id"])
        reopened = CandidateDockerBackend(**backend.config)
        manager = CandidateExecutionManager(self.store, run_id, backend=reopened)
        with patch.object(reopened, "_connect") as connect, patch.object(reopened, "_command") as command, \
             patch.object(reopened, "_rpc") as rpc:
            self.assertEqual(manager.receive(actor["run_id"]), [])
            connect.assert_not_called()
            command.assert_not_called()
            rpc.assert_not_called()

    def test_receive_persists_before_forward_and_replays_exact_core_messages(self):
        self.start()
        self.backend.outputs = [{"message_id": "resume", "sequence": 1, "payload": {"type": "resume", "after_sequence": 0}}]
        values = self.manager.receive(self.actor)
        self.assertEqual([row["envelope"] for row in read_program_messages(self.store, self.actor, direction="inbound")], values)
        self.assertEqual(self.manager.receive(self.actor), values)
        self.assertEqual(self.manager.receive(self.actor, after_sequence=1), [])
        with self.assertRaises(ValueError):
            self.manager.receive(self.actor, after_sequence=True)

    def test_delivery_requires_saved_exact_envelope_and_current_authority(self):
        self.start()
        envelope = append_program_message(self.store, self.actor, "error", {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"})["envelope"]
        self.manager.deliver(self.actor, envelope)
        changed = deepcopy(envelope)
        changed["payload"]["code"] = "changed"
        with self.assertRaises(ValueError):
            self.manager.deliver(self.actor, changed)
        begin_candidate_close(self.store, self.candidate_run["id"])
        self.assertIsNone(self.manager.deliver(self.actor, envelope))
        self.assertEqual(len(self.backend.delivered), 1)

    def test_wrong_actor_or_service_cause_cannot_reuse_manager(self):
        self.start()
        with self.assertRaises(ValueError):
            self.manager.ensure(self.procedure)
        with self.assertRaises(ValueError):
            self.manager.start_candidate(self.journal, {**self.params, "task": "other"})
        wrong = CandidateExecutionManager(self.store, self.f.run, backend=self.backend)
        with self.assertRaises(ValueError):
            wrong.ensure(self.actor)

    def test_private_replay_rechecks_authority_and_preserves_original_envelope(self):
        execution = self.start()
        submissions = self.backend.submissions
        envelope = append_program_message(self.store, self.actor, "error", {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"})["envelope"]
        attempt = candidate_replay_id("original-resume-journal", envelope["message_id"])
        with patch.object(self.backend, "replay_input", wraps=self.backend.replay_input) as replay:
            receipt = self.manager.replay(self.actor, envelope, replay_id=attempt)
            self.assertEqual(receipt, {"replay_id": attempt, "message_id": "error", "sequence": envelope["sequence"], "phase": "sent"})
            replay.assert_called_once_with(execution["submission_id"], envelope, replay_id=attempt)
            changed = deepcopy(envelope)
            changed["payload"]["code"] = "changed"
            with self.assertRaisesRegex(ValueError, "exact authorized"):
                self.manager.replay(self.actor, changed, replay_id=attempt)
            begin_candidate_close(self.store, self.candidate_run["id"])
            self.assertIsNone(self.manager.replay(self.actor, envelope, replay_id=attempt))
            self.assertEqual(replay.call_count, 1)
        self.assertEqual(self.backend.submissions, submissions)

    def test_private_replay_transport_loss_preserves_attempt_without_submission(self):
        execution = self.start()
        submissions = self.backend.submissions
        envelope = read_program_messages(self.store, self.actor, direction="outbound")[0]["envelope"]
        with patch.object(self.backend, "replay_input", side_effect=OSError("private socket unavailable")):
            self.assertEqual(self.manager.replay(self.actor, envelope, replay_id="attempt"), {
                "replay_id": "attempt", "message_id": envelope["message_id"], "sequence": 1, "phase": "unconfirmed"})
        reopened = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        self.assertEqual(reopened.replay(self.actor, envelope, replay_id="attempt")["phase"], "sent")
        self.assertEqual(self.backend.submissions, submissions)
        self.assertTrue(read_execution(self.store, execution["execution_id"])["state"]["uncertainty"])

    @staticmethod
    def output_messages(count):
        return [{"message_id": "output-" + str(sequence), "sequence": sequence,
                 "payload": {"type": "resume", "after_sequence": 0}} for sequence in range(1, count + 1)]

    def test_terminal_output_larger_than_one_page_is_saved_before_available_result(self):
        execution = self.start()
        self.backend.outputs = self.output_messages(205)
        self.backend.stop = True
        observed = self.manager.observe(self.actor)
        saved = read_program_messages(self.store, self.actor, direction="inbound", limit=1000)
        self.assertEqual([item["envelope"] for item in saved], self.backend.outputs)
        self.assertEqual(observed["result"]["status"], "available")
        self.assertEqual(observed["execution_id"], execution["execution_id"])

    def test_unconfirmed_provider_intents_do_not_block_terminal_drain(self):
        execution = self.start()
        self.backend.outputs = self.output_messages(2)
        self.backend.stop = True
        with tempfile.TemporaryDirectory() as temporary:
            caps = {"max_line_bytes": 4096, "max_messages": 3, "max_journal_bytes": 65536}
            channel = ChannelStore(Journal(temporary, {"test": "terminal-channel-capacity"}), caps)
            submission = execution["submission_id"]
            start = execution["input"]["start"]
            channel.save(submission, "outbound", start)
            channel.save_replay(submission, "unconfirmed-replay", start)
            channel.save(submission, "outbound", {"message_id": "unconfirmed-delivery", "sequence": 2,
                "payload": {"type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}})

            def acquire(identity, *, after_sequence, limit):
                for value in self.backend.outputs:
                    channel.save(identity, "inbound", value)
                return channel.outputs(identity, after_sequence, limit)

            with patch.object(self.backend, "poll_output", side_effect=acquire):
                observed = self.manager.observe(self.actor)
            self.assertEqual(observed["result"]["status"], "available")
            self.assertEqual(observed["backend_execution_id"], execution["backend_execution_id"])
            self.assertEqual([item["envelope"] for item in read_program_messages(
                self.store, self.actor, direction="inbound")], self.backend.outputs)

    def test_exact_output_page_multiple_requires_empty_terminal_page(self):
        self.start()
        self.backend.outputs = self.output_messages(200)
        self.backend.stop = True
        with patch.object(self.backend, "poll_output", wraps=self.backend.poll_output) as poll:
            observed = self.manager.observe(self.actor)
        self.assertEqual([call.kwargs["after_sequence"] for call in poll.call_args_list], [0, 100, 200])
        self.assertEqual(observed["result"]["status"], "available")

    def test_interrupted_terminal_drain_keeps_pending_and_reopens_original_watermark(self):
        execution = self.start()
        self.backend.outputs = self.output_messages(205)
        self.backend.stop = True
        original = self.backend.poll_output

        def interrupted(identity, *, after_sequence, limit):
            if after_sequence >= 100:
                raise OSError("lost output-page response")
            return original(identity, after_sequence=after_sequence, limit=limit)

        with patch.object(self.backend, "poll_output", side_effect=interrupted):
            observed = self.manager.observe(self.actor)
        self.assertEqual((observed["state"]["status"], observed["state"]["uncertainty"]), ("succeeded", False))
        self.assertEqual(observed["result"]["status"], "pending")
        self.assertEqual(len(read_program_messages(self.store, self.actor, direction="inbound", limit=1000)), 100)
        self.assertTrue(any(item["path"] == "executions/" + execution["execution_id"]
                            for item in evaluation_close_blockers(self.store, self.run)))
        manager = CandidateExecutionManager(self.store, self.run, backend=self.backend)
        count = self.backend.submissions
        with patch.object(self.backend, "poll_output", wraps=original) as poll:
            recovered = manager.ensure(self.actor)
        self.assertEqual([call.kwargs["after_sequence"] for call in poll.call_args_list], [100, 200, 205])
        self.assertEqual(len(read_program_messages(self.store, self.actor, direction="inbound", limit=1000)), 205)
        self.assertEqual(recovered["result"]["status"], "available")
        self.assertEqual(recovered["backend_execution_id"], execution["backend_execution_id"])
        self.assertEqual(self.backend.submissions, count)

    def test_result_racing_a_nonterminal_state_cannot_bypass_later_drain_failure(self):
        self.start()
        with patch.object(self.backend, "submission_result", return_value={"status": "available", "value": 0, "usage": [], "issues": []}):
            observed = self.manager.observe(self.actor)
        self.assertEqual(observed["state"]["status"], "running")
        self.assertEqual(observed["result"]["status"], "pending")
        self.assertNotIn("value", observed["result"])
        self.backend.stop = True
        with patch.object(self.backend, "poll_output", side_effect=TimeoutError):
            observed = self.manager.observe(self.actor)
        self.assertEqual(observed["state"]["status"], "succeeded")
        self.assertEqual(observed["result"]["status"], "pending")

    def test_terminal_output_bound_violation_remains_unsettled(self):
        execution = self.start()
        self.backend.outputs = self.output_messages(1001)
        self.backend.stop = True
        with self.assertRaisesRegex(ValueError, "message bound"):
            self.manager.observe(self.actor)
        saved = read_execution(self.store, execution["execution_id"])
        self.assertEqual(saved["result"]["status"], "pending")
        self.assertEqual(len(read_program_messages(self.store, self.actor, direction="inbound", limit=1000)), 1000)

    def test_transient_channel_failure_is_unconfirmed_and_exact_message_survives(self):
        execution = self.start()
        envelope = append_program_message(self.store, self.actor, "error", {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"})["envelope"]
        with patch.object(self.backend, "deliver_input", side_effect=OSError("socket not ready")):
            self.assertEqual(self.manager.deliver(self.actor, envelope)["phase"], "unconfirmed")
        self.assertTrue(read_execution(self.store, execution["execution_id"])["state"]["uncertainty"])
        with patch.object(self.backend, "poll_output", side_effect=OSError("socket not ready")):
            self.assertEqual(self.manager.receive(self.actor), [])
        self.assertEqual(self.manager.deliver(self.actor, envelope)["phase"], "sent")
        with patch.object(self.backend, "poll_output", side_effect=ValueError("corrupt receipt")):
            with self.assertRaisesRegex(ValueError, "corrupt"):
                self.manager.receive(self.actor)

    def test_measurement_use_links_only_actual_binding_and_keeps_original_interval(self):
        execution = self.start()
        self.f.fixture.open("program-connection", run=self.run)
        request = {"submission_id": "program-measurement", "participant": "participant", "purpose": "final",
            "candidate_run_id": self.candidate_run["id"], "instance": self.f.instance, "connection_id": "program-connection"}
        journal = accept_request(self.store, channel="service", scope_id=self.procedure, actor_run_id=self.procedure,
            evaluation_run_id=self.run, request_id="measure", method="measure", params={"request": request})["journal_id"]
        measurement = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator")
        identity = measurement["measurement_id"]
        self.manager.measurement_use(self.actor, identity)
        original = read_measurement(self.store, identity)["execution_use"]
        self.manager.measurement_use(self.actor, identity)
        self.assertEqual(read_measurement(self.store, identity)["execution_use"], original)
        self.manager.measurement_use(self.actor, identity, finished=True)
        final = read_measurement(self.store, identity)["execution_use"]
        self.assertEqual(final[0]["start"], original[0]["start"])
        self.assertIn("end", final[0])
        self.assertIn({"kind": "measurement", "id": identity}, read_execution(self.store, execution["execution_id"])["links"])
        with self.assertRaises(ValueError):
            self.manager.measurement_use(self.actor, self.f.candidate_run)


if __name__ == "__main__":
    unittest.main()
