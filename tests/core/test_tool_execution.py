"""Authenticated tool execution and recovery using an explicit non-isolated double."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import test_evaluation_ledger as fixture
from test_function_runtime import BackendDouble, raw_output
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import accept_request, lookup_request, save_request_progress
from optpilot._experiment_store import database
from optpilot._tool_execution import PARAMS_SCHEMA, ToolExecutionBroker, make_tool_resolution
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.procedure_services import ProcedureService, ProcedureServiceGateway, procedure_service_resolution


class ToolDouble:
    """Only a broker fixture; the production resolver rejects this provider."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.preparations, self.submissions, self.observations, self.cancels = [], [], [], []
        self.submit_calls = 0
        self.state, self.result_status, self.value = "succeeded", "available", 7
        self.usage, self.final = [], []
        self.lose_submit = self.lose_cancel = self.lose_result = False
        self.bad_second = self.version_drift = self.invalid_second = False
        self.after_prepare = None
        self.native_id = True
        self.metered = False

    def binding(self, store):
        return {"adapter": {**self.fixture.function, "options_schema": {"type": "null"}},
                "config": {"fixture": True}, "credentials": {}}

    def describe(self):
        meters = {"credits": {"unit": "credit", "enforcement": []}}
        if self.metered:
            meters[EXECUTION_COUNT_METER] = {"unit": "executions", "enforcement": ["admission"]}
        return {"backend_id": "tool-fixture", "config_schema": True, "input_schema": PARAMS_NATIVE,
                "request_schema": PARAMS_NATIVE, "result_schema": True,
                "tools": {"increment": {"arguments_schema": {"type": "integer"}, "result_schema": {"type": "integer"}}},
                "meters": meters}

    def prepare_tool(self, name, arguments, limits):
        self.preparations.append((name, deepcopy(arguments), deepcopy(limits)))
        second = len(self.preparations) % 2 == 0
        ready = not (second and self.bad_second)
        estimates = {EXECUTION_COUNT_METER: 1} if self.metered else {}
        result = {"ready": ready, "issues": [] if ready else ["declined"], "estimates": estimates,
                  "versions": ["changed" if second and self.version_drift else "fixed"]}
        if ready:
            result["request"] = {"tool": name, "arguments": arguments}
        if second and self.invalid_second:
            result["request"] = "malformed"
        if self.after_prepare:
            self.after_prepare()
        return result

    def status(self, submission):
        result = {"status": self.state, "uncertainty": False, "native": {"private": "hidden"}}
        if self.native_id:
            result["backend_execution_id"] = "native:" + submission
        return result

    def submit(self, submission, request):
        self.submit_calls += 1
        original = next((item for item in self.submissions if item[0] == submission), None)
        if original is None:
            self.submissions.append((submission, deepcopy(request)))
        else:
            assert original == (submission, request)
        with database(self.fixture.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id=?", (submission,)).fetchone()
            assert row is not None
            hold = db.execute("SELECT execution_id FROM evaluation_budget_reservations WHERE submission_id=?", (submission,)).fetchone()
            assert hold[0] == row[0]
        if self.lose_submit:
            self.lose_submit = False
            raise ConnectionError("response lost after native effect")
        return self.status(submission)

    def inspect(self, submission, backend_execution_id=None):
        self.observations.append(submission)
        return self.status(submission)

    def submission_result(self, submission):
        if self.lose_result:
            self.lose_result = False
            raise ConnectionError("result response lost")
        result = {"status": self.result_status, "usage": deepcopy(self.usage), "issues": []}
        if self.result_status in ("available", "incomplete"):
            result["value"] = self.value
        return result

    def results(self, identity):
        return self.submission_result(identity.removeprefix("native:"))

    def final_usage(self, submission, backend_execution_id=None):
        return deepcopy(self.final)

    def cancel(self, identity):
        self.cancels.append(identity)
        self.state, self.result_status, self.final = "cancelled", "unavailable", []
        if self.lose_cancel:
            self.lose_cancel = False
            raise ConnectionError("cancel response lost")
        return {"accepted": True, "reason": "cancelled original"}

    def cancel_submission(self, submission, request):
        self.cancel("native:" + submission)
        return self.status(submission)


PARAMS_NATIVE = {"type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
                 "properties": {"tool": {"type": "string"}, "arguments": True}}


class ToolExecutionTest(unittest.TestCase):
    def setUp(self):
        fixture.EvaluationLedgerTest.setUp(self)
        self.permission = BackendDouble(self)
        self.permission.output = raw_output("true")
        self.provider = ToolDouble(self)
        self.providers = {"tools": self.provider}
        self.launch()

    def launch(self, run_id="tools-run", *, budget_fixture=False):
        self.resolution = make_tool_resolution(self.store, self.providers)
        self.runtime["spec"]["backends"]["tools"] = self.provider.binding(self.store)
        allocate_evaluation(self.store, self.version, self.runtime, run_id=run_id)
        # The real runner binds its handlers before admission.
        gate = nullcontext()
        if budget_fixture:
            with self.assertRaisesRegex(ValueError, "supports empty/trial_count"):
                ToolExecutionBroker(self.store, run_id, self.providers, self.resolution)
            # Substitute only the prelaunch scope check to exercise metered
            # broker settlement against the real fixed budget in the ledger.
            gate = patch("optpilot._tool_execution.fixed_definition", return_value=self.document)
        with gate:
            self.broker = ToolExecutionBroker(self.store, run_id, self.providers, self.resolution)
        self.services = {"use_tool": ProcedureService(PARAMS_SCHEMA, True, self.handle, binding={"tools": self.resolution})}
        service_resolution = procedure_service_resolution(self.store, self.services, evaluation_version=self.version,
                                                         permission_backend=self.permission)
        self.actor = admit_evaluation(self.store, run_id, resolution={"tools": self.resolution,
            "procedure_services": service_resolution})["procedure_run_id"]
        self.gateway = ProcedureServiceGateway(self.store, run_id, self.services, self.permission)

    def handle(self, store, journal, params):
        return self.broker.execute(journal)

    def request(self, identity="tool-call", **params):
        return {"id": identity, "method": "use_tool", "params": {"backend": "tools", "tool": "increment", "arguments": 6, **params}}

    def dispatch(self, identity="tool-call", **params):
        return self.gateway.dispatch(self.actor, self.request(identity, **params))

    def journal(self, identity="tool-call"):
        with database(self.store) as db:
            row = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='service' AND request_id=?", (identity,)).fetchone()
        return lookup_request(self.store, row[0])

    def execution(self):
        return read_execution(self.store, self.journal()["progress"]["tool_execution"]["execution_id"])

    def hold(self):
        return find_budget_reservation(self.store, "tool-fixture", "tool:" + self.journal()["journal_id"])

    def end(self):
        with database(self.store) as db:
            db.execute("UPDATE evaluation_actors SET activity_ended_at=9999999999 WHERE run_id=?", (self.actor,))
            db.commit()

    def test_success_exact_business_value_and_terminal_replay_without_provider_io(self):
        self.assertEqual(self.dispatch(), {"id": "tool-call", "outcome": "ok", "value": 7})
        self.assertEqual(len(self.provider.preparations), 2)
        self.assertEqual(len(self.provider.submissions), 1)
        self.assertIsNotNone(self.hold()["closed_at"])
        journal = self.journal()
        with patch.object(self.provider, "inspect", side_effect=AssertionError("must replay")), \
                patch.object(self.provider, "final_usage", side_effect=AssertionError("already settled")):
            self.assertEqual(self.broker.execute(journal["journal_id"]), {"outcome": "ok", "value": 7})
        self.assertEqual(self.broker.pending(), [])

    def test_concurrent_request_and_lost_submit_response_never_resubmit(self):
        self.provider.lose_submit = True
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.dispatch(), range(3)))
        self.assertTrue(all(item["outcome"] == "ok" for item in results), results)
        self.assertEqual(len(self.provider.submissions), 1)
        self.assertEqual(len(self.provider.preparations), 2)

    def test_genuine_permission_denial_never_prepares_or_creates_tool_marker(self):
        self.permission.output = raw_output("false")
        self.assertEqual(self.dispatch()["error"]["code"], "permission_denied")
        self.assertEqual(self.provider.preparations, [])
        with self.assertRaises(ValueError):
            self.broker.execute(self.journal()["journal_id"])

    def test_bare_service_journal_is_not_permission_proof(self):
        request = accept_request(self.store, channel="service", scope_id=self.actor,
                                         evaluation_run_id="tools-run", actor_run_id=self.actor, request_id="forged", method="use_tool",
                                         params=self.request()["params"])
        with self.assertRaises(ValueError):
            self.broker.execute(request["journal_id"])
        self.assertEqual(self.provider.preparations, [])

    def test_unknown_namespace_and_invalid_arguments_are_terminal_rejections(self):
        for index, params in enumerate(({"backend": "environment-only"}, {"tool": "unknown"}, {"arguments": "bad"})):
            with self.subTest(params=params):
                result = self.dispatch(str(index), **params)
                self.assertEqual(result["outcome"], "rejected", result)
                self.assertEqual(result["error"]["code"], "invalid_tool")
        self.assertEqual(self.provider.preparations, [])

    def test_second_preparation_rejection_releases_hold(self):
        self.provider.bad_second = True
        self.assertEqual(self.dispatch()["outcome"], "rejected")
        self.assertIsNotNone(self.hold()["closed_at"])
        self.assertEqual(self.provider.submissions, [])

    def test_second_preparation_version_drift_releases_hold(self):
        self.provider.version_drift = True
        self.assertEqual(self.dispatch()["outcome"], "rejected")
        self.assertIsNotNone(self.hold()["closed_at"])
        self.assertEqual(self.provider.submissions, [])

    def test_malformed_second_preparation_releases_hold(self):
        self.provider.invalid_second = True
        self.assertEqual(self.dispatch()["outcome"], "rejected")
        self.assertIsNotNone(self.hold()["closed_at"])
        self.assertEqual(self.provider.submissions, [])

    def test_tool_result_schema_blocks_native_value(self):
        self.provider.value = {"native_secret": "should not escape"}
        reply = self.dispatch()
        self.assertEqual(reply["outcome"], "failed")
        self.assertNotIn("native_secret", json.dumps(reply))
        self.assertEqual(self.execution()["result"]["value"], self.provider.value)

    def test_only_available_success_is_business_value(self):
        self.provider.result_status = "incomplete"
        self.assertEqual(self.dispatch()["outcome"], "failed")
        self.assertNotIn("value", self.dispatch())

    def test_transient_incomplete_native_result_does_not_freeze_false_failure(self):
        self.provider.result_status, self.provider.final = "incomplete", None
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.provider.result_status, self.provider.final = "available", []
        self.assertEqual(self.dispatch()["outcome"], "ok")
        self.assertEqual(len(self.provider.submissions), 1)

    def test_final_usage_acquisition_can_complete_original_business_result(self):
        self.provider.result_status = "incomplete"
        def acquire_final(submission, backend_execution_id=None):
            self.provider.result_status = "available"
            return []
        with patch.object(self.provider, "final_usage", side_effect=acquire_final):
            self.assertEqual(self.dispatch()["outcome"], "ok")

    def test_late_final_usage_survives_terminal_service_and_is_attributed(self):
        self.provider.final = None
        self.assertEqual(self.dispatch()["outcome"], "ok")
        self.assertIsNone(self.hold()["closed_at"])
        self.assertEqual(self.broker.pending(), [self.journal()["journal_id"]])
        self.end()
        self.provider.final = [{"cost_id": "late-cost", "meter": "credits", "amount": 3, "record_ids": []}]
        self.broker.tick()
        self.assertEqual(self.execution()["result"]["usage"], self.provider.final)
        self.assertIsNotNone(self.hold()["closed_at"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_usage_allocations WHERE cost_id='late-cost'").fetchone()[0], 1)
        self.assertEqual(self.broker.pending(), [])

    def test_metered_tool_holds_capacity_until_final_count_then_settles_exactly_once(self):
        evaluation = deepcopy(self.document)
        evaluation["spec"]["budget"]["limits"] = [{"meter": EXECUTION_COUNT_METER, "limit": 1,
                                                    "enforcement": "admission"}]
        self.version = register_definition(self.store, evaluation, artifact_id="metered-tool-evaluation")["ref"]
        self.provider.metered = True
        self.provider.final = None
        self.launch("metered-tools-run", budget_fixture=True)
        result = self.dispatch()
        self.assertEqual(result["outcome"], "ok", result)
        self.assertEqual(self.provider.preparations[-1][-1], [{"meter": EXECUTION_COUNT_METER,
                                                               "limit": 1, "enforcement": "admission"}])
        self.assertIsNone(self.hold()["closed_at"])

        original_marker = self.broker._marker

        def lose_rejection_ack(journal, **kwargs):
            if kwargs.get("settled") and journal["request_id"] == "other-request":
                raise RuntimeError("interrupted after recording the rejection")
            return original_marker(journal, **kwargs)

        with patch.object(self.broker, "_marker", side_effect=lose_rejection_ack):
            self.assertEqual(self.dispatch("other-request")["error"]["code"], "handler_unconfirmed")
        with patch("optpilot._tool_execution.reserve_execution_budget",
                   side_effect=AssertionError("a durable rejection cannot reserve again")):
            pending = self.dispatch("other-request")
        self.assertEqual(pending["error"]["code"], "tool_budget_rejected")
        self.assertEqual(self.dispatch("other-request"), pending)
        self.assertEqual(self.dispatch(), result)
        self.assertEqual(self.provider.submit_calls, 1)

        self.provider.final = [
            {"cost_id": "original-native-count", "meter": EXECUTION_COUNT_METER, "amount": 1, "record_ids": []},
            {"cost_id": "original-native-credit", "meter": "credits", "amount": 2, "record_ids": []},
        ]
        self.broker.tick()
        hold = self.hold()
        self.assertEqual(hold["closing"]["final_cost_ids"], ["original-native-count"])
        self.assertEqual(hold["closing"]["metering_evidence"]["cost_ids"],
                         ["original-native-count", "original-native-credit"])
        self.assertEqual(self.dispatch("new-request")["error"]["code"], "tool_budget_rejected")
        self.broker.tick()
        self.assertEqual(self.dispatch(), result)
        self.assertEqual(self.hold(), hold)
        self.assertEqual(self.provider.submit_calls, 1)

    def test_activity_end_during_pure_preparation_never_submits(self):
        self.provider.after_prepare = self.end
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.broker.tick()
        self.assertEqual(self.provider.submissions, [])
        self.assertEqual(self.execution()["state"]["status"], "rejected")
        self.assertIsNotNone(self.hold()["closed_at"])

    def test_cancel_lost_acknowledgement_is_not_repeated(self):
        self.provider.state, self.provider.result_status, self.provider.final = "running", "pending", None
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.end()
        self.provider.lose_cancel = True
        self.broker.tick()
        self.broker.tick()
        self.assertEqual(len(self.provider.cancels), 1)
        self.assertEqual(self.execution()["state"]["status"], "cancelled")
        self.assertIsNotNone(self.hold()["closed_at"])
        cancellation = self.broker.cancellations.read(self.execution()["execution_id"])
        self.assertEqual(cancellation["phase"], "terminal")
        self.assertEqual(cancellation["terminal"]["value"]["status"], "cancelled")

    def test_cancel_intent_crash_before_provider_admission_resumes_exact_tombstone(self):
        class ControllerCrash(BaseException):
            pass

        with patch.object(self.provider, "submit", side_effect=ConnectionError("before provider admission")):
            self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.end()
        execution = self.execution()
        with patch.object(self.provider, "cancel_submission", side_effect=ControllerCrash), self.assertRaises(ControllerCrash):
            self.broker.tick()
        self.assertEqual(self.provider.cancels, [])
        self.assertEqual(self.broker.cancellations.read(execution["execution_id"])["phase"], "dispatched")
        original_inspect = self.provider.inspect
        def inspect(submission, native_id=None):
            if not self.provider.cancels:
                raise ValueError("Unknown tool submission identity.")
            return original_inspect(submission, native_id)
        with patch.object(self.provider, "inspect", side_effect=inspect), \
                patch.object(self.provider, "cancel_submission", wraps=self.provider.cancel_submission) as cancel:
            self.broker = ToolExecutionBroker(self.store, "tools-run", self.providers, self.resolution)
            self.broker.tick()
            cancel.assert_called_once_with(execution["submission_id"], execution["request"])
        self.assertEqual(self.provider.submissions, [])
        self.assertEqual(self.execution()["execution_id"], execution["execution_id"])
        self.assertEqual(self.execution()["state"]["status"], "cancelled")
        self.assertFalse(self.execution()["state"]["uncertainty"])
        self.assertIsNotNone(self.hold()["closed_at"])
        self.assertEqual(self.broker.pending(), [])

    def test_unfinished_cancel_retries_original_intent_until_native_end(self):
        self.provider.state, self.provider.result_status, self.provider.final = "running", "pending", None
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.end()
        execution = self.execution()
        with patch.object(self.provider, "cancel_submission", return_value=self.provider.status(execution["submission_id"])):
            self.broker.tick()
        cancellation = self.broker.cancellations.read(execution["execution_id"])
        self.assertEqual(cancellation["phase"], "dispatched")
        self.assertEqual(cancellation["unconfirmed"]["error"]["code"], "tool_cancellation_pending")
        self.assertIsNone(self.hold()["closed_at"])
        with patch.object(self.provider, "cancel_submission", wraps=self.provider.cancel_submission) as cancel:
            self.broker.tick()
            cancel.assert_called_once_with(execution["submission_id"], execution["request"])
        self.assertEqual(self.execution()["state"]["status"], "cancelled")
        self.assertIsNotNone(self.hold()["closed_at"])

    def test_terminal_without_native_id_result_recovery(self):
        self.provider.native_id, self.provider.lose_result = False, True
        self.provider.state, self.provider.result_status = "rejected", "unavailable"
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.assertEqual(self.dispatch()["outcome"], "failed")
        self.assertEqual(len(self.provider.submissions), 1)
        self.assertIsNotNone(self.hold()["closed_at"])

    def test_marker_protected_and_missing_private_history_fails_closed(self):
        self.provider.lose_submit = True
        self.dispatch()
        journal = self.journal()
        with self.assertRaises(ValueError):
            save_request_progress(self.store, journal["journal_id"], {"tool_execution": {}})
        self.broker.journal.path.unlink()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            ToolExecutionBroker(self.store, "tools-run", self.providers, self.resolution)

    def test_post_dispatch_malformed_evidence_stays_unconfirmed(self):
        self.provider.lose_submit = True
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        with patch.object(self.provider, "submission_result", return_value={"status": "invalid"}):
            reply = self.dispatch()
        self.assertEqual(reply["outcome"], "unconfirmed")
        self.assertEqual(len(self.provider.submissions), 1)
        self.assertEqual(self.dispatch()["outcome"], "ok")

    def test_crash_before_provider_admission_resumes_same_intent(self):
        with patch.object(self.provider, "submit", side_effect=ConnectionError("crashed before provider admission")):
            self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        original = self.execution()["execution_id"]
        self.assertEqual(self.provider.submissions, [])
        self.assertEqual(self.dispatch()["outcome"], "ok")
        self.assertEqual(self.execution()["execution_id"], original)
        self.assertEqual(len(self.provider.submissions), 1)

    def test_created_but_not_started_provider_intent_is_resumed(self):
        self.provider.state, self.provider.result_status, self.provider.final = "accepted", "pending", None
        self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.provider.state, self.provider.result_status, self.provider.final = "succeeded", "available", []
        self.assertEqual(self.dispatch()["outcome"], "ok")
        self.assertEqual(self.provider.submit_calls, 2)
        self.assertEqual(len(self.provider.submissions), 1)

    def test_crash_before_provider_admission_can_be_tombstoned_after_actor_end(self):
        with patch.object(self.provider, "submit", side_effect=ConnectionError("crashed before provider admission")):
            self.assertEqual(self.dispatch()["outcome"], "unconfirmed")
        self.end()
        self.broker.tick()
        self.assertEqual(self.provider.submissions, [])
        self.assertEqual(self.execution()["state"]["status"], "cancelled")
        self.assertIsNotNone(self.hold()["closed_at"])


if __name__ == "__main__":
    unittest.main()
