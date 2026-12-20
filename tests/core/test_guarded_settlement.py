"""The independent observer only settles a confirmed original terminal run."""

from contextlib import ExitStack
from copy import deepcopy
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from optpilot import _batch_runner as batch
from optpilot import _guarded_settlement as monitor
from optpilot._content_identity import request_digest
from optpilot._docker_execution_contract import FORMAT
from optpilot._docker_execution_journal import SubmissionConflict
from optpilot._docker_execution_procedure_host import GuardedProcedureHost


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.host = object.__new__(GuardedProcedureHost)
        self.host.backend_id = "deployment"
        self.host.backend = Mock(config={"image_id": "image"}, implementation="source")
        native = {"stdin": {"start": {"program_run_id": "actor", "role": "procedure"}}}
        request = {"input": deepcopy(native), "format": FORMAT, "backend_id": "deployment", "image_id": "image",
                   "hard_deadline": 123, "implementation": "source", "host_guard": "pid1-usr1.v1",
                   "procedure_channel": "isolated-stdio.v1"}
        binding = {"config": deepcopy(self.host.backend.config)}
        description = {"backend_id": "deployment"}
        self.run = {"id": "run", "admitted_at": 50, "procedure_run_id": "actor", "sealed_at": None,
                    "resolution": {"batch": {"host": {}, "procedure_backend": binding,
                                             "procedure_description": description}}}
        self.execution = {"execution_id": "id", "submission_id": "procedure:actor", "request": request,
                          "cause_journal_id": None, "backend_execution_id": "container", "input": native,
                          "backend_binding": deepcopy(binding), "backend_description": deepcopy(description),
                          "backend_id": "deployment", "request_digest": request_digest(request),
                          "links": [{"kind": "evaluation_run", "id": "run"}, {"kind": "program_run", "id": "actor"}]}
        self.offer = {"run": "run", "execution": "id", "container": "container", "deadline": 123,
                      "store": "store", "adapter": None, "digest": request_digest(request), "started": "when"}
        self.limits = [{"meter": "wall_time_seconds", "enforcement": "hard", "deadline": 123}]
        self.job = {"container_id": "container", "phase": "start_intent", "request": request,
                    "native": {"Created": "when", "State": {"StartedAt": "when"}}}

    def test_ownership_deadline_and_program_are_independent_checks(self):
        monitor._check_scope(self.offer, self.run, self.execution, self.host, self.limits)
        for key in ("run", "container", "execution", "deadline", "digest"):
            with self.subTest(key=key), self.assertRaises(SubmissionConflict):
                monitor._check_scope({**self.offer, key: "other"}, self.run, self.execution, self.host, self.limits)
        for key, value in (("cause_journal_id", "service"), ("submission_id", "procedure:different"),
                           ("links", self.execution["links"][:1]), ("links", self.execution["links"] +
                            [{"kind": "program_run", "id": "another"}]), ("backend_binding", {}),
                           ("backend_description", {}), ("backend_id", "replacement")):
            with self.subTest(key=key), self.assertRaises(SubmissionConflict):
                monitor._check_scope(self.offer, self.run, {**self.execution, key: value}, self.host, self.limits)
        for key, value in (("image_id", "other"), ("format", "other"), ("implementation", "other")):
            altered = {**self.execution["request"], key: value}
            digest = request_digest(altered)
            with self.subTest(key=key), self.assertRaises(SubmissionConflict):
                monitor._check_scope({**self.offer, "digest": digest}, self.run,
                                     {**self.execution, "request": altered, "request_digest": digest},
                                     self.host, self.limits)
        self.execution["input"]["stdin"]["start"]["role"] = "candidate"
        with self.assertRaises(SubmissionConflict):
            monitor._check_scope(self.offer, self.run, self.execution, self.host, self.limits)

    def test_replaced_ledger_stops_before_any_database_open(self):
        with TemporaryDirectory() as folder, patch.object(monitor, "read_evaluation") as read:
            ledger = Path(folder) / "experiments.sqlite3"
            ledger.touch()
            offer = {**self.offer, "store": folder, "ledger": monitor._inode(ledger)}
            ledger.rename(ledger.with_suffix(".old"))
            ledger.touch()
            with self.assertRaises(SubmissionConflict):
                monitor._bound(offer, self.host)
            read.assert_not_called()

    def test_guard_must_check_live_container_before_acknowledging(self):
        ready = Mock()
        with patch.object(monitor, "_bound", return_value=(self.run, self.execution)), patch.object(
                self.host, "_original_job", return_value=({}, self.job)), patch.object(
                monitor, "_verify_target", side_effect=SubmissionConflict("changed")):
            with self.assertRaises(SubmissionConflict):
                monitor._monitor(self.offer, self.host, None, armed=ready)
        ready.assert_not_called()
        self.host.backend.inspect.assert_not_called()

    def test_no_settlement_on_pending_result_or_missing_stop_proof(self):
        state = {"status": "failed", "backend_execution_id": "container", "uncertainty": False,
                 "native": {"state": {"StartedAt": "when"}, "created_at": "when"}}
        self.host.backend.inspect.return_value = state
        with ExitStack() as stack:
            stack.enter_context(patch.object(monitor, "_bound", return_value=(self.run, self.execution)))
            proof = stack.enter_context(patch.object(monitor, "hard_terminal", return_value=False))
            results = stack.enter_context(patch.object(self.host, "results", return_value={"status": "pending"}))
            writes = [stack.enter_context(patch.object(module, fn)) for module, fn in
                      [(monitor, "update_execution"), (monitor, "record_actor_state"), (batch, "settle_if_ready")]]
            self.assertFalse(monitor._reconcile(self.offer, self.host, None, self.job))
            results.assert_not_called()
            proof.return_value = True
            self.assertFalse(monitor._reconcile(self.offer, self.host, None, self.job))
            results.assert_called_once_with("container")
            state["native"]["state"]["StartedAt"] = "restarted"
            with self.assertRaises(SubmissionConflict):
                monitor._reconcile(self.offer, self.host, None, self.job)
            self.run["sealed_at"] = 120
            self.assertTrue(monitor._reconcile(self.offer, self.host, None, self.job))
            for write in writes:
                write.assert_not_called()

    def test_recovered_running_observation_still_requires_transfer_before_release(self):
        runner = object.__new__(batch.BatchEvaluationRunner)
        runner.procedure_backend, runner.host = self.host, SimpleNamespace()
        runner.store, runner.run_id = "store", "run"
        runner.procedure_execution_id, runner.procedure_submission = "id", "procedure:actor"
        saved = {**self.execution, "backend_execution_id": None,
                 "state": {"status": "prepared", "uncertainty": True}}
        confirmed = {"status": "running", "uncertainty": False, "backend_execution_id": "container"}
        self.host.backend.inspect.return_value = confirmed
        self.host.backend.journal.read.return_value = self.job
        with patch.object(self.host, "_original_job", return_value=({}, self.job)), patch.object(
                batch, "update_execution", return_value={**self.execution, "state": confirmed}) as update, patch.object(
                monitor, "arm_settlement", side_effect=SubmissionConflict("no ownership")) as arm, patch(
                "optpilot._docker_execution_procedure_host.ensure_supervised") as release:
            with self.assertRaises(SubmissionConflict):
                runner._observe_procedure(saved)
            update.assert_called_once_with("store", "id", state=confirmed)
            arm.assert_called_once()
            self.assertEqual(arm.call_args.args[3]["backend_execution_id"], "container")
            release.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "the monitor uses a POSIX file lock")
    def test_incompatible_live_monitor_never_authorizes_a_second_owner(self):
        import fcntl
        with TemporaryDirectory() as folder, patch.object(self.host, "_original_job", return_value=({}, self.job)):
            (Path(folder) / "experiments.sqlite3").touch()
            lock = Path(folder) / "settler"
            self.host.store = Mock()
            self.host.store.lock_file.return_value = lock
            with lock.open("wb") as fd, patch.object(monitor.subprocess, "Popen") as spawn:
                fd.write(b"other ownership")
                fd.flush()
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(SubmissionConflict):
                    monitor.arm_settlement(folder, "run", self.host, self.execution)
                spawn.assert_not_called()


class IdleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.binding = {"provider_id": "p", "deployment": {"configuration": "demo"}}
        self.connection = {"connection_id": "c", "evaluation_run_id": "run", "environment_version": "env",
            "resolution": self.binding, "poll_cursor": "offset", "system_id": "s",
            "session": {"coordinator_id": "coordinator:run"}}
        self.coordinator = Mock(store="store", coordinator_id="coordinator:run")
        self.coordinator.adapter_request.return_value = {"journal_id": "j"}
        self.reply = {"journal_id": "j", "request_id": "batch:cleanup:run:c", "evaluation_run_id": "run",
            "channel": "adapter", "connection_id": "c", "environment_version": "env", "parent_journal_id": None,
            "actor_run_id": None, "step_key": None, "method": "close", "params": {"connection_id": "c", "action": "terminate"}}
        self.return_close({"outcome": "ok", "value": {"disconnected": True, "terminated": True}})

    def return_close(self, result):
        self.reply["terminal"] = result
        self.reply["progress"] = {"adapter_transport": {"binding": self.binding,
            "received": {"result_digest": request_digest(result)}}}
        self.coordinator.dispatch.return_value = self.reply

    def test_only_exact_executor_intents_are_eligible_for_replay(self):
        poll = {**self.reply, "method": "poll", "request_id": "batch-read:1",
                "params": {"connection_id": "c", "after": "offset", "limit": 100}}
        for req in (poll, self.reply):
            self.assertTrue(monitor._cleanup_only(req, self.connection, self.binding))
            for change in ({"parent_journal_id": "foreign"}, {"actor_run_id": "actor"}, {"channel": "service"},
                           {"request_id": "service:close"}, {"connection_id": "other"}, {"method": "submit_call"},
                           {"evaluation_run_id": "other"}, {"environment_version": "foreign"},
                           {"params": {"connection_id": "c", "action": "disconnect"}},
                           {"progress": {"adapter_transport": {"binding": {"provider_id": "other"}}}}):
                with self.subTest(change=change):
                    self.assertFalse(monitor._cleanup_only({**req, **change}, self.connection, self.binding))

    def test_interrupted_call_observation_is_bound_to_the_call_provider_and_action(self):
        self.return_close({"outcome": "ok", "value": {"status": "running"}})
        args = {"connection_id": "c", "call_id": "original"}
        inspect = {**self.reply, "method": "inspect_call", "request_id": "batch-read:q", "params": args}
        cancel = {**self.reply, "method": "cancel_call", "request_id": "batch:cleanup:terminate:s:original",
                  "params": {**args, "cancel_id": "terminate:s:original"}}
        for request in (inspect, cancel):
            self.assertTrue(monitor._saved_observation(request, self.connection, {"original"}))
            self.assertFalse(monitor._saved_observation(request, self.connection, {"other"}))
            for fields in ({"evaluation_run_id": "other"}, {"connection_id": "wrong"}, {"parent_journal_id": "user"},
                           {"request_id": "new"}, {"method": "submit_call"}, {"method": "set_access"},
                           {"params": {**args, "cancel_id": "other"}}, {"progress": {}},
                           {"terminal": {"outcome": "ok", "value": {"status": "succeeded"}}}):
                with self.subTest(request=request["method"], change=fields):
                    self.assertFalse(monitor._saved_observation({**request, **fields}, self.connection, {"original"}))

    def test_cancel_ack_alone_never_confirms_exit_and_lost_ack_still_gets_a_read(self):
        from contextlib import nullcontext

        coordinator = self.coordinator
        coordinator.adapter_request.side_effect = lambda name, *a, **kw: {"method": name}
        call = {"system_id": "s", "execution_ids": ["exec"], "state": {"status": "running"}}
        ended = {"state": {"status": "failed", "uncertainty": False, "uncertain_about": [], "result_status": "unavailable"}}
        for ack, stopped, result in ((False, True, False), (True, False, False), (True, True, True)):
            with self.subTest(ack=ack, stopped=stopped), patch.object(
                    monitor, "read_database", return_value=nullcontext(None)), patch.object(
                    monitor, "_observations", return_value=[]), patch.object(
                    monitor, "_observe_call", side_effect=[ack, True]) as observe, patch(
                    "optpilot._evaluation_calls.read_call", side_effect=[call, ended]), patch.object(
                    monitor, "read_execution", return_value={"state": {"status": "failed"}, "result": {"status": "available"}}), patch.object(
                    monitor, "hard_terminal", return_value=stopped):
                self.assertEqual(monitor._confirm_call(coordinator, self.connection, "original"), result)
                self.assertEqual([c.args[2]["method"] for c in observe.call_args_list], ["cancel_call", "inspect_call"])
                self.assertEqual(coordinator.adapter_request.call_args_list[-2].args[1]["cancel_id"], "terminate:s:original")

    def test_incomplete_or_foreign_receipt_never_marks_connection_closed(self):
        with patch.object(monitor, "_matches_session", return_value=True), patch.object(monitor, "close_connection") as close:
            for result in (None, {"outcome": "failed"}, {"outcome": "ok", "value": {"disconnected": True, "terminated": False}},
                           {"outcome": "ok", "value": {"disconnected": False, "terminated": True}}):
                self.return_close(result)
                self.assertFalse(monitor._close_idle(self.coordinator, self.connection))
            self.return_close({"outcome": "ok", "value": {"disconnected": True, "terminated": True}})
            self.reply["progress"]["adapter_transport"]["received"]["result_digest"] = "wrong"
            self.assertFalse(monitor._close_idle(self.coordinator, self.connection))
            self.reply["progress"] = {}
            self.assertFalse(monitor._close_idle(self.coordinator, self.connection))
            close.assert_not_called()

    def test_replay_after_lost_ack_reuses_original_close_identity(self):
        with patch.object(monitor, "_matches_session", return_value=True), patch.object(
                monitor, "read_connection", return_value=self.connection), patch.object(monitor, "close_connection") as close:
            self.coordinator.poll.side_effect = [{}, monitor.ChannelClosed("ack"), {}, {}]
            with self.assertRaises(monitor.ChannelClosed):
                monitor._close_idle(self.coordinator, self.connection)
            close.assert_not_called()
            self.assertTrue(monitor._close_idle(self.coordinator, self.connection))
            first, second = self.coordinator.adapter_request.call_args_list
            self.assertEqual(first, second)
            self.assertEqual(first.kwargs["identity"], "batch:cleanup:run:c")
            close.assert_called_once_with("store", close_journal_id="j", coordinator_id="coordinator:run")

    def test_unknown_poll_or_replaced_session_prevents_closure(self):
        for matches, polls in (([False], []), ([True], [None]), ([True], [{}, None]), ([True, False], [{}, {}])):
            with self.subTest(matches=matches, polls=polls), patch.object(monitor, "_matches_session", side_effect=matches), patch.object(
                    monitor, "read_connection", return_value=self.connection), patch.object(monitor, "close_connection") as close:
                self.coordinator.reset_mock()
                self.coordinator.poll.side_effect = polls
                self.assertFalse(monitor._close_idle(self.coordinator, self.connection))
                if len(polls) < 2:
                    self.coordinator.dispatch.assert_not_called()
                close.assert_not_called()

    def test_no_attach_for_missing_authority_and_no_fresh_work_at_cutoff(self):
        offer = {"store": "store", "adapter": {"execution": "a"}, "deadline": 101}
        with patch("optpilot._guarded_batch_adapter.reconcile_guarded_adapter", return_value=False), patch(
                "optpilot._guarded_batch_adapter.reconnect_guarded_adapter") as attach, patch.object(
                monitor, "_recovery_scope", return_value=None) as check, patch.object(monitor.time, "time", return_value=100) as clock:
            with self.assertRaises(monitor.BudgetAdmissionRejected):
                monitor._settle_adapter(offer, {"id": "run"}, Mock())
            check.assert_not_called()
            clock.return_value = 1
            self.assertFalse(monitor._settle_adapter(offer, {"id": "run"}, Mock()))
            check.assert_called_once()
            attach.assert_not_called()


class ClosureTests(unittest.TestCase):
    def test_no_adapter_shutdown_while_another_effect_is_open(self):
        finish = Mock(return_value=True)
        for path in ("executions/foreign", "requests/pending", "connections/live", "scores/unsaved"):
            pending = [{"path": "executions/adapter"}, {"path": path}]
            with self.subTest(path=path), patch.object(batch, "_runner_close_blockers", return_value=pending):
                self.assertEqual(batch.settle_if_ready("store", "run", adapter_id="adapter", finish_adapter=finish), pending)
        finish.assert_not_called()

    def test_adapter_confirmation_is_followed_by_a_new_closure_audit(self):
        effect = [{"path": "requests/pending"}]
        for confirmed, now in [(False, []), (True, effect), (True, [])]:
            finish = Mock(return_value=confirmed)
            with self.subTest(confirmed=confirmed, new=now), patch.object(
                    batch, "_runner_close_blockers", side_effect=[[{"path": "executions/adapter"}], now]) as audit, patch.object(
                    batch, "record_evaluation_activity_end") as end, patch.object(batch, "seal_evaluation") as seal:
                remaining = batch.settle_if_ready("store", "run", adapter_id="adapter", finish_adapter=finish)
                finish.assert_called_once()
                self.assertEqual(audit.call_count, 2 if confirmed else 1)
                self.assertEqual(bool(remaining), not confirmed or bool(now))
                self.assertEqual(end.called, confirmed and not now)
                self.assertEqual(seal.called, confirmed and not now)
