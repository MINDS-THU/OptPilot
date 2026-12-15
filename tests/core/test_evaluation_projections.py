"""Request-specific input cuts, durable projection causes and safe feedback."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import test_evaluation_system_requests as fixtures
import test_evaluation_records as record_fixtures
from optpilot._evaluation_call_updates import reconcile_call_records, reconcile_call_request
from optpilot._evaluation_calls import admit_program_submission, bind_call_arguments, prepare_call_submission, read_call
from optpilot._evaluation_computations import admit_computation, computation_measurement_ids, finish_computation, read_computation
from optpilot._evaluation_measurements import (
    admit_measurement, bind_context_computation, confirm_control_change, finish_measurement,
    read_measurement, request_measurement_close, stage_control_change, start_measurement,
)
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._evaluation_program_messages import append_program_message, read_program_messages, record_program_message
from optpilot._evaluation_projections import admit_projection, finish_projection, read_feedback_input, read_observation_input, read_projection
from optpilot._evaluation_records import register_message_stream
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._evaluation_sources import read_function_sources
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_system_requests import assign_system_request, current_reply_handle, ingest_system_request
from optpilot._experiment_store import database, encode, transaction


def boundary(position, at, system_time=None):
    return {"position": position, "wall_time": at, "system_time": system_time}


class EvaluationProjectionsTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationSystemRequestsTest()
        original = fixtures.fixtures.EvaluationMeasurementTests.save

        def save(instance, document, name):
            document = deepcopy(document)
            if name == "interactive-task":
                decision = document["spec"]["decisions"]["choose"]
                decision["observe"] = deepcopy(decision["observe"])
                decision["observe"].update(sources={
                    "request": {"kind": "request"},
                    "latest": {"kind": "events", "name": "sensor", "take": "latest", "window": "system", "missing": "pass"},
                    "history": {"kind": "events", "name": "sensor", "take": "history", "window": "measurement", "missing": "pass"},
                }, schema={"type": ["integer", "null"]})
                decision["response"] = {"sources": {"feedback": {"kind": "feedback"},
                    "result": {"kind": "feedback", "pointer": "/result", "missing": "pass"}},
                    "project": instance.function, "schema": {"type": ["integer", "null"]}}
                if self._testMethodName == "test_missing_required_source_is_frozen_without_function_attempt":
                    decision["observe"]["sources"]["latest"]["missing"] = "error"
                if self._testMethodName == "test_continuous_request_initial_keeps_original_cut":
                    decision["observe"]["delivery"] = "continuous"
                if self._testMethodName == "test_unowned_decision_rejection_cannot_run_another_bindings_response":
                    document["spec"]["decisions"]["not-owned"] = deepcopy(decision)
            if name == "interactive-candidate" and self._testMethodName == "test_unowned_decision_rejection_cannot_run_another_bindings_response":
                document["spec"]["implementations"][0]["bindings"]["zz-other"] = {
                    "kind": "value", "decision": "not-owned", "value": 2,
                    "invoke": {"when": "on_start", "operation": "work"},
                }
            return original(instance, document, name)

        original_register = record_fixtures.register_definition

        def register(store, document, **kwargs):
            document = deepcopy(document)
            if document["kind"] == "EnvironmentInterface":
                document["spec"]["operations"]["work"]["request_data_schema"] = {"type": ["integer", "null"]}
            return original_register(store, document, **kwargs)

        original_append = fixtures.append_program_message
        original_running = fixtures.fixtures.EvaluationMeasurementTests.running

        def running(instance):
            if self._testMethodName != "test_unowned_decision_rejection_cannot_run_another_bindings_response":
                return original_running(instance)
            measurement = instance.admit()
            for assignment in measurement["assignments"]:
                journal = accept_request(instance.store, channel="adapter", scope_id="", request_id=assignment["assignment_id"],
                    method="set_access", params={"connection_id": measurement["connection_id"],
                        "assignment_id": assignment["assignment_id"], "expected_revision": assignment["revision"],
                        "active": True, "control": assignment["control"]}, evaluation_run_id=instance.run,
                    environment_version=instance.fixture.environment, connection_id=measurement["connection_id"], at=7)["journal_id"]
                stage_control_change(instance.store, assignment["assignment_id"], adapter_journal_id=journal, coordinator_id="coordinator")
                reconcile_request(instance.store, journal, {"outcome": "ok", "value": {
                    "assignment_id": assignment["assignment_id"], "revision": 1, "active": True, "boundary": boundary(0, 8)}}, at=8)
                confirm_control_change(instance.store, adapter_journal_id=journal, coordinator_id="coordinator", at=9)
            return instance.start(measurement)

        def append(*args, **kwargs):
            if self._testMethodName == "test_rejected_submission_before_join_remains_evidence_without_projection" and args[3]["type"] == "measurement_started":
                return None
            return original_append(*args, **kwargs)

        with patch.object(fixtures.fixtures.EvaluationMeasurementTests, "save", save), patch.object(record_fixtures, "register_definition", register), patch.object(fixtures, "append_program_message", append), patch.object(fixtures.fixtures.EvaluationMeasurementTests, "running", running):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor, self.measurement = self.f.store, self.f.actor, self.f.measurement
        self.inbound = 0

    def request(self, name="r1", data=17, at=13, *, system_time=None):
        request, record = self.f.request(name, data=data, at=at, system_time=system_time)
        assign_system_request(self.store, "system", name, 0, self.f.target, coordinator_id="coordinator", at=at+0.1)
        return current_reply_handle(self.store, "system", name)["handle"], record

    def plan(self, handle, **changes):
        return read_observation_input(self.store, self.actor, **{"measurement_id": self.measurement["measurement_id"],
            "decision": "choose", "reply_handle": handle, "sender_ids": ["interactive-sender"], **changes})

    def finish(self, admitted, value=0, *, error=None, at=30):
        args = {"output": value} if error is None else {"error": error}
        finish_computation(self.store, admitted["computation_id"], at=at, **args)
        return finish_projection(self.store, admitted["computation_id"], at=at+1)

    def test_j17_j18_keep_per_record_cut_and_finish_out_of_order(self):
        before = self.f.record({"type": "event", "event": "sensor", "data": 1}, at=12, system_time=40)
        first, first_record = self.request("r1", 17, 13, system_time=41)
        between = self.f.record({"type": "event", "event": "sensor", "data": 2}, at=14, system_time=42)
        second, second_record = self.request("r2", 18, 15, system_time=43)
        late = self.f.record({"type": "event", "event": "sensor", "data": 3}, at=16, system_time=39)
        third, _ = self.request("r3", 19, 17, system_time=44)
        one, two, three = self.plan(first), self.plan(second), self.plan(third)
        self.assertEqual(one["source"]["input"]["sources"]["request"], {"available": True, "value": 17})
        self.assertEqual(two["source"]["input"]["sources"]["request"]["value"], 18)
        self.assertEqual(one["source"]["input"]["sources"]["latest"]["value"]["record_id"], before)
        self.assertEqual(two["source"]["input"]["sources"]["latest"]["value"]["record_id"], between)
        self.assertEqual(one["cause"]["trigger"]["original_record_id"], first_record)
        self.assertEqual(two["cause"]["trigger"]["original_record_id"], second_record)
        self.assertEqual(one["source"]["input"]["context"]["read_at"], boundary(2, 13, 41))
        self.assertEqual(two["source"]["input"]["context"]["read_at"], boundary(4, 15, 43))
        late_record = three["source"]["input"]["sources"]["latest"]["value"]
        self.assertEqual(late_record["record_id"], late)
        self.assertEqual((late_record["wall_time"], late_record["system_time"]), (16, 39))
        a = admit_projection(self.store, one, resolution={}, at=17)
        b = admit_projection(self.store, two, resolution={}, at=17)
        self.assertEqual(computation_measurement_ids(self.store, a["computation_id"]), [self.measurement["measurement_id"]])
        delivered_b, delivered_a = self.finish(b, 18), self.finish(a, 17, at=32)
        self.assertLess(delivered_b["delivery"]["sequence"], delivered_a["delivery"]["sequence"])
        self.assertEqual(delivered_a["delivery"]["envelope"]["payload"]["reply_handle"], first)
        self.assertEqual(delivered_b["delivery"]["envelope"]["payload"]["reply_handle"], second)
        self.assertEqual(self.plan(first), one)
        self.assertEqual(admit_projection(self.store, one, resolution={}, at=0)["computation_id"], a["computation_id"])
        self.assertEqual(finish_projection(self.store, a["computation_id"], at=0), delivered_a)

    def test_parallel_admission_and_delivery_keep_one_computation_and_envelope(self):
        handle, _ = self.request()
        plan = self.plan(handle)
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(lambda _: admit_projection(self.store, plan, resolution={}, at=15), range(3)))
        self.assertEqual(len({row["computation_id"] for row in rows}), 1)
        finish_computation(self.store, rows[0]["computation_id"], output=None, at=16)
        with ThreadPoolExecutor(max_workers=3) as pool:
            outputs = list(pool.map(lambda _: finish_projection(self.store, rows[0]["computation_id"], at=17), range(3)))
        self.assertTrue(all(value == outputs[0] for value in outputs))
        self.assertIn("data", outputs[0]["delivery"]["envelope"]["payload"])
        self.assertIsNone(outputs[0]["delivery"]["envelope"]["payload"]["data"])

    def test_forged_source_cut_grant_or_recipient_cannot_gain_a_projection(self):
        handle, _ = self.request()
        original = self.plan(handle)
        for field in ("input", "recipient", "grant", "cut"):
            plan = deepcopy(original)
            if field == "input":
                plan["source"]["input"]["sources"]["request"]["value"] = 18
            elif field == "recipient":
                plan["cause"]["actor_run_id"] = "another-actor"
            elif field == "grant":
                plan["cause"]["sender_ids"] = []
            else:
                plan["source"]["input"]["context"]["read_at"]["position"] = 999
            with self.subTest(field=field), self.assertRaises(ValueError):
                admit_projection(self.store, plan, resolution={}, at=15)
        with self.assertRaises(ValueError):
            self.plan(handle, sender_ids=[])
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["record_ids"], [])

    def test_projection_failure_and_schema_failure_do_not_expose_errors(self):
        for index, failure in enumerate(("error", "schema")):
            handle, _ = self.request("r" + str(index), at=13+index)
            row = admit_projection(self.store, self.plan(handle), resolution={}, at=16)
            result = self.finish(row, value={"secret": "invalid result"}, error="secret internal failure" if failure == "error" else None, at=20+index*2)
            payload = result["delivery"]["envelope"]["payload"]
            self.assertFalse(payload["available"])
            self.assertNotIn("data", payload)
            self.assertNotIn("error", payload)
            self.assertNotIn("secret", encode(payload))
            if failure == "schema":
                self.assertEqual(read_computation(self.store, row["computation_id"])["output"], {"secret": "invalid result"})

    def test_missing_required_source_is_frozen_without_function_attempt(self):
        handle, _ = self.request()
        plan = self.plan(handle)
        self.assertEqual(plan["source"]["missing_error"], ["latest"])
        row = admit_projection(self.store, plan, at=15)
        self.assertEqual(row["error"]["kind"], "source_unavailable")
        self.assertEqual(read_computation(self.store, row["computation_id"])["attempts"], [])
        result = finish_projection(self.store, row["computation_id"], at=16)
        self.assertFalse(result["delivery"]["envelope"]["payload"]["available"])
        self.assertNotIn("data", result["delivery"]["envelope"]["payload"])

    def test_continuous_request_initial_keeps_original_cut(self):
        handle, _ = self.request()
        plan = self.plan(handle)
        self.assertEqual(plan["cause"]["trigger"]["kind"], "request")
        self.assertEqual(plan["cause"]["notice"]["phase"], "initial")
        self.assertEqual(plan["source"]["input"]["context"]["read_at"], boundary(1, 13))

    def test_unassociated_request_source_is_unavailable_not_null(self):
        handle, _ = self.request()
        plan = self.plan(handle)
        snapshot = read_function_sources(self.store, self.measurement["measurement_id"], slot="observe",
            context=plan["source"]["input"]["context"], sender_ids=["interactive-sender"], decision="choose")
        self.assertEqual(snapshot["input"]["sources"]["request"], {"available": False})
        self.assertEqual(snapshot["missing_error"], ["request"])

    def test_request_null_is_available_and_projection_null_is_delivered(self):
        handle, _ = self.request(data=None)
        plan = self.plan(handle)
        self.assertEqual(plan["source"]["input"]["sources"]["request"], {"available": True, "value": None})
        row = admit_projection(self.store, plan, resolution={}, at=15)
        payload = self.finish(row, None)["delivery"]["envelope"]["payload"]
        self.assertTrue(payload["available"])
        self.assertIsNone(payload["data"])

    def test_identity_conflict_and_failed_delivery_transaction_keep_original_input(self):
        event = self.f.record({"type": "event", "event": "sensor", "data": 1}, at=12)
        handle, _ = self.request()
        plan = self.plan(handle)
        row = admit_projection(self.store, plan, resolution={}, at=15)
        changed = deepcopy(plan)
        changed["source"]["input"]["sources"]["request"]["value"] = 999
        with self.assertRaises(IdentityConflict):
            admit_projection(self.store, changed, resolution={}, at=16)
        with self.assertRaises(IdentityConflict):
            admit_projection(self.store, plan, resolution={"changed": True}, at=16)
        self.assertEqual(read_projection(self.store, row["computation_id"])["source"], plan["source"])
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["record_ids"], [event])
        finish_computation(self.store, row["computation_id"], output=0, at=16)
        with patch("optpilot._evaluation_program_messages._append_program_message", side_effect=RuntimeError("delivery cut")):
            with self.assertRaisesRegex(RuntimeError, "delivery cut"):
                finish_projection(self.store, row["computation_id"], at=17)
        self.assertIsNone(read_projection(self.store, row["computation_id"])["delivery"])
        self.assertEqual(finish_projection(self.store, row["computation_id"], at=18)["delivery"]["envelope"]["payload"]["data"], 0)

    def test_closed_handle_keeps_completed_projection_evidence_without_late_delivery(self):
        handle, _ = self.request()
        plan = self.plan(handle)
        row = admit_projection(self.store, plan, resolution={}, at=15)
        closed = self.f.record({"type": "request_closed", "request_id": "r1", "reason": "withdrawn"}, at=16)
        ingest_system_request(self.store, closed, coordinator_id="coordinator", at=16)
        result = self.finish(row, 17, at=17)
        self.assertIsNone(result["delivery"])
        self.assertEqual(result["output"], 17)
        self.assertEqual(self.plan(handle), plan)
        self.assertEqual(finish_projection(self.store, row["computation_id"], at=20), result)

    def test_new_recipient_reads_original_request_before_its_measurement(self):
        request, original_record = self.f.request("old", data=17, at=13)
        self.f.record({"type": "event", "event": "sensor", "data": 99}, at=14)
        f = self.f.f
        journal = f.journal(f.request(submission_id="later-measurement"), at=16)
        later = admit_measurement(self.store, service_journal_id=journal, coordinator_id="coordinator", at=17)
        assignment = later["assignments"][0]
        control = accept_request(self.store, channel="adapter", scope_id="", request_id="later-control", method="set_access",
            params={"connection_id": later["connection_id"], "assignment_id": assignment["assignment_id"], "expected_revision": 0,
                    "active": True, "control": None}, evaluation_run_id=f.run, environment_version=f.fixture.environment,
            connection_id=later["connection_id"], at=18)
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=control["journal_id"], coordinator_id="coordinator")
        reconcile_request(self.store, control["journal_id"], {"outcome": "ok", "value": {
            "assignment_id": assignment["assignment_id"], "revision": 1, "active": True, "boundary": boundary(2, 19)}}, at=19)
        confirm_control_change(self.store, adapter_journal_id=control["journal_id"], coordinator_id="coordinator", at=19.1)
        later = start_measurement(self.store, later["measurement_id"], coordinator_id="coordinator", boundary=boundary(2, 20), at=20)
        context = {"measurement_id": later["measurement_id"], "measurement_start": boundary(2, 20), "measurement_end": None,
                   "read_at": boundary(2, 20), "interval": {"start": boundary(2, 20), "end": boundary(2, 20)}}
        computation = admit_computation(self.store, f.run, purpose="context", owner_version=f.task, function_pointer="/spec/context/project",
            cause_key="later-context", input={"sources": {}, "context": context}, resolution={})
        finish_computation(self.store, computation["computation_id"], output=None, at=21)
        bind_context_computation(self.store, later["measurement_id"], computation["computation_id"], coordinator_id="coordinator", at=22)
        append_program_message(self.store, self.actor, "later-start", {"type": "measurement_started", "measurement_id": later["measurement_id"],
            "decisions": ["choose"], "context": None}, at=23)
        assign_system_request(self.store, "system", "old", 0, {**self.f.target, "measurement_id": later["measurement_id"]}, coordinator_id="coordinator", at=24)
        handle = current_reply_handle(self.store, "system", "old")["handle"]
        plan = self.plan(handle, measurement_id=later["measurement_id"])
        self.assertEqual(plan["cause"]["trigger"]["original_record_id"], original_record)
        self.assertEqual(plan["source"]["input"]["context"]["read_at"], boundary(1, 13))
        self.assertEqual(plan["source"]["input"]["sources"]["history"], {"available": True, "value": []})
        row = admit_projection(self.store, plan, resolution={}, at=25)
        self.assertEqual(self.finish(row, 17)["delivery"]["envelope"]["payload"]["data"], 17)

    def make_call(self, *, value=2, at=14, decision="choose"):
        self.inbound += 1
        submission = {"type": "submit_value", "submission_id": "submission-" + str(self.inbound),
                      "measurement_id": self.measurement["measurement_id"], "decision": decision, "operation": "work", "value": value}
        message = {"message_id": "input-" + str(self.inbound), "sequence": self.inbound, "payload": submission}
        record_program_message(self.store, self.actor, "inbound", message, at=at)
        call = admit_program_submission(self.store, self.actor, message["message_id"], coordinator_id="coordinator", at=at)
        if call["state"]["status"] == "rejected":
            return call
        call = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=at+1)
        proofs = {}
        for step, owner, pointer, value in (
            ("scope", self.f.f.task, "/spec/decisions/choose/arguments_scope", {"operation": "work", "arguments": call["arguments"], "request": None, "parameters": None}),
            ("permissions", self.f.f.evaluation if self.f.f.run == "run" else self.f.f.run, "/spec/permissions", {"principal": call["principal"], "service": "submit_value", "arguments": {k: v for k, v in submission.items() if k != "type"}}),
        ):
            if step == "permissions":
                with database(self.store) as db:
                    owner = db.execute("SELECT evaluation_version FROM evaluation_runs WHERE id=?", (self.f.f.run,)).fetchone()[0]
            row = admit_computation(self.store, self.f.f.run, purpose="call_"+step, owner_version=owner, function_pointer=pointer,
                cause_key="call:" + call["call_id"] + ":" + step, input=value, resolution={})
            finish_computation(self.store, row["computation_id"], output=True, at=at+2)
            proofs[step] = row["computation_id"]
        register_message_stream(self.store, connection_id=self.measurement["connection_id"], sender_id="core", coordinator_id="coordinator", at=at+2)
        return prepare_call_submission(self.store, call["call_id"], scope_computation_id=proofs["scope"],
            permissions_computation_id=proofs["permissions"], coordinator_id="coordinator", sender_id="core", at=at+3)

    def test_feedback_uses_its_receipt_after_later_result_and_failure_does_not_mutate_call(self):
        call = self.make_call()
        progress = self.f.record({"type": "call_progress", "call_id": call["call_id"], "data": 4}, at=20)
        reconcile_call_records(self.store, call["call_id"], [progress], coordinator_id="coordinator", at=21)
        result = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=22)
        reconcile_call_records(self.store, call["call_id"], [result], coordinator_id="coordinator", at=23)
        old, current = read_feedback_input(self.store, call["call_id"], record_id=progress), read_feedback_input(self.store, call["call_id"], record_id=result)
        self.assertEqual(old["source"]["input"]["sources"]["feedback"]["value"]["progress"], 4)
        self.assertEqual(old["source"]["input"]["sources"]["result"], {"available": False})
        self.assertEqual(current["source"]["input"]["sources"]["result"]["value"], 9)
        self.assertEqual(old["source"]["input"]["context"]["read_at"], boundary(2, 21))
        frozen_call = read_call(self.store, call["call_id"])
        row = admit_projection(self.store, old, resolution={}, at=24)
        self.assertIn(progress, read_measurement(self.store, self.measurement["measurement_id"])["record_ids"])
        delivered = self.finish(row, error="private response failure", at=25)
        payload = delivered["delivery"]["envelope"]["payload"]
        self.assertEqual(payload["category"], "progress")
        self.assertNotIn("data", payload)
        self.assertEqual(read_call(self.store, call["call_id"]), frozen_call)
        self.assertEqual(read_feedback_input(self.store, call["call_id"], record_id=progress), old)

    def test_local_rejection_omits_unbound_arguments_and_keeps_private_error_out_of_notice(self):
        call = self.make_call(value="invalid")
        plan = read_feedback_input(self.store, call["call_id"])
        feedback = plan["source"]["input"]["sources"]["feedback"]["value"]
        self.assertEqual(feedback["status"], "rejected")
        self.assertNotIn("arguments", feedback)
        row = admit_projection(self.store, plan, resolution={}, at=15)
        result = self.finish(row, error="hidden", at=16)
        payload = result["delivery"]["envelope"]["payload"]
        self.assertEqual(payload["status"], "rejected")
        self.assertNotIn("error", payload)
        self.assertNotIn("data", payload)

    def test_unknown_decision_rejection_has_generic_terminal_feedback_without_projection(self):
        for decision in ("unknown", ""):
            call = self.make_call(decision=decision)
            self.assertEqual(call["state"]["status"], "rejected")
            plan = read_feedback_input(self.store, call["call_id"])
            self.assertIsNone(plan["source"]["function_pointer"])
            self.assertIsNone(plan["source"]["input"])
            result = admit_projection(self.store, plan, at=15)
            self.assertIsNone(result["computation_id"])
            payload = result["delivery"]["envelope"]["payload"]
            self.assertEqual((payload["category"], payload["status"]), ("terminal", "rejected"))
            self.assertNotIn("data", payload)
            self.assertNotIn("error", payload)
            self.assertEqual(admit_projection(self.store, plan, at=0), result)

    def test_rejected_submission_before_join_remains_evidence_without_projection(self):
        call = self.make_call()
        self.assertEqual(call["state"]["status"], "rejected")
        with self.assertRaisesRegex(ValueError, "joined the measurement"):
            read_feedback_input(self.store, call["call_id"])
        self.assertEqual(read_call(self.store, call["call_id"]), call)

    def test_unowned_decision_rejection_cannot_run_another_bindings_response(self):
        call = self.make_call(decision="not-owned")
        self.assertEqual(call["state"]["status"], "rejected")
        plan = read_feedback_input(self.store, call["call_id"])
        self.assertIsNone(plan["source"]["function_pointer"])
        self.assertIsNone(plan["source"]["input"])
        result = admit_projection(self.store, plan, at=15)
        self.assertEqual(result["delivery"]["envelope"]["payload"]["status"], "rejected")
        self.assertNotIn("data", result["delivery"]["envelope"]["payload"])

    def test_invalid_progress_and_missing_historical_receipt_cannot_be_projected(self):
        call = self.make_call()
        invalid = self.f.record({"type": "call_progress", "call_id": call["call_id"], "data": "secret-bad-type"}, at=20)
        reconcile_call_records(self.store, call["call_id"], [invalid], coordinator_id="coordinator", at=21)
        with self.assertRaisesRegex(ValueError, "Invalid call evidence"):
            read_feedback_input(self.store, call["call_id"], record_id=invalid)
        valid = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=22)
        reconcile_call_records(self.store, call["call_id"], [valid], coordinator_id="coordinator", at=23)
        with database(self.store) as db, transaction(db):
            progress = json.loads(db.execute("SELECT progress_json FROM evaluation_requests WHERE journal_id=?", (call["adapter_journal_id"],)).fetchone()[0])
            progress.pop("call_record_observations")
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), call["adapter_journal_id"]))
        with self.assertRaisesRegex(ValueError, "original saved"):
            read_feedback_input(self.store, call["call_id"], record_id=valid)

    def test_method_snapshot_receipt_produces_status_only_and_is_frozen(self):
        call = self.make_call()
        snapshot = {"call_id": call["call_id"], "status": "succeeded", "uncertainty": False,
                    "uncertain_about": [], "result_status": "pending"}
        journal = accept_request(self.store, channel="adapter", scope_id="", request_id="inspect-pending", method="inspect_call",
            params={"connection_id": call["connection_id"], "call_id": call["call_id"]}, evaluation_run_id=self.f.f.run,
            environment_version=call["environment_version"], connection_id=call["connection_id"], at=20)
        reconcile_request(self.store, journal["journal_id"], {"outcome": "ok", "value": snapshot}, at=21)
        reconcile_call_request(self.store, call["call_id"], adapter_journal_id=journal["journal_id"], coordinator_id="coordinator", at=22)
        original = lookup_request(self.store, journal["journal_id"])["progress"]["call_reconciliation"]
        self.assertEqual(original["observations"][0]["snapshot"], snapshot)
        self.assertEqual(original["observations"][0]["boundary"], boundary(1, 22))
        plan = read_feedback_input(self.store, call["call_id"], adapter_journal_id=journal["journal_id"])
        self.assertIsNone(plan["source"]["function_pointer"])
        row = admit_projection(self.store, plan, at=23)
        self.assertIsNone(row["computation_id"])
        self.assertEqual(row["delivery"]["envelope"]["payload"]["category"], "status")
        self.assertNotIn("data", row["delivery"]["envelope"]["payload"])
        reconcile_call_request(self.store, call["call_id"], adapter_journal_id=journal["journal_id"], coordinator_id="coordinator", at=0)
        self.assertEqual(lookup_request(self.store, journal["journal_id"])["progress"]["call_reconciliation"], original)
        self.assertEqual(admit_projection(self.store, plan, at=24)["delivery"], row["delivery"])
        self.assertEqual(len(read_program_messages(self.store, self.actor, direction="outbound")), 3)

    def test_duplicate_terminal_records_recover_first_projection_cut_and_identity(self):
        call = self.make_call()
        plans = []
        for timestamp in (20, 22):
            record = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=timestamp)
            reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator", at=timestamp+1)
            plans.append(read_feedback_input(self.store, call["call_id"], record_id=record))
        first = admit_projection(self.store, plans[0], resolution={}, at=24)
        second = admit_projection(self.store, plans[1], resolution={}, at=25)
        self.assertEqual(first["computation_id"], second["computation_id"])
        self.assertEqual(second["source"], plans[0]["source"])
        self.assertEqual(self.finish(first, 9)["delivery_id"], second["delivery_id"])

    def test_call_observation_receipt_and_snapshot_roll_back_together(self):
        from optpilot import _evaluation_call_updates as updates

        call = self.make_call()
        record = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=20)
        original = updates._update

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("receipt cut")

        with patch.object(updates, "_update", interrupted), self.assertRaisesRegex(RuntimeError, "receipt cut"):
            reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator", at=21)
        self.assertEqual(read_call(self.store, call["call_id"]), call)
        self.assertNotIn("call_record_observations", lookup_request(self.store, call["adapter_journal_id"])["progress"])
        reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator", at=22)
        receipt = lookup_request(self.store, call["adapter_journal_id"])["progress"]["call_record_observations"]
        reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator", at=0)
        self.assertEqual(lookup_request(self.store, call["adapter_journal_id"])["progress"]["call_record_observations"], receipt)

    def test_admission_failure_rolls_back_computation_and_source_attachment(self):
        self.f.record({"type": "event", "event": "sensor", "data": 1}, at=12)
        handle, _ = self.request()
        plan = self.plan(handle)
        with patch("optpilot._evaluation_projections._attach_record_ids", side_effect=RuntimeError("source cut")):
            with self.assertRaisesRegex(RuntimeError, "source cut"):
                admit_projection(self.store, plan, resolution={}, at=15)
        self.assertEqual(read_measurement(self.store, self.measurement["measurement_id"])["record_ids"], [])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_computations WHERE purpose='decision_observe'").fetchone()[0], 0)

    def test_uncertainty_only_update_does_not_recompute_terminal_business_feedback(self):
        call = self.make_call()
        snapshot = {"call_id": call["call_id"], "status": "succeeded", "uncertainty": True,
                    "uncertain_about": ["effects"], "result_status": "available", "result": 9}
        first = self.f.record({"type": "call_status", "snapshot": snapshot}, at=20)
        reconcile_call_records(self.store, call["call_id"], [first], coordinator_id="coordinator", at=21)
        original = admit_projection(self.store, read_feedback_input(self.store, call["call_id"], record_id=first), resolution={}, at=22)
        self.finish(original, 9, at=23)
        updated = {**snapshot, "uncertainty": False, "uncertain_about": []}
        second = self.f.record({"type": "call_status", "snapshot": updated}, at=25)
        reconcile_call_records(self.store, call["call_id"], [second], coordinator_id="coordinator", at=26)
        notice = read_feedback_input(self.store, call["call_id"], record_id=second)
        self.assertEqual(notice["cause"]["notice"]["category"], "status")
        self.assertIsNone(notice["source"]["function_pointer"])
        delivered = admit_projection(self.store, notice, at=27)
        self.assertNotIn("data", delivered["delivery"]["envelope"]["payload"])
        third = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=28)
        reconcile_call_records(self.store, call["call_id"], [third], coordinator_id="coordinator", at=29)
        duplicate = read_feedback_input(self.store, call["call_id"], record_id=third)
        self.assertEqual(duplicate["cause"]["identity"], original["projection_id"])
        self.assertEqual(admit_projection(self.store, duplicate, at=30)["computation_id"], original["computation_id"])

    def test_late_feedback_after_measurement_end_is_retained_but_closed_actor_gets_no_new_data(self):
        call = self.make_call()
        closed = request_measurement_close(self.store, self.measurement["measurement_id"], "procedure", coordinator_id="coordinator", at=20)
        assignment = closed["assignments"][0]
        revoke = accept_request(self.store, channel="adapter", scope_id="", request_id="revoke", method="set_access",
            params={"connection_id": call["connection_id"], "assignment_id": assignment["assignment_id"],
                    "expected_revision": assignment["revision"], "active": False, "control": None},
            evaluation_run_id=self.f.f.run, environment_version=call["environment_version"], connection_id=call["connection_id"], at=21)
        stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=revoke["journal_id"], coordinator_id="coordinator")
        reconcile_request(self.store, revoke["journal_id"], {"outcome": "ok", "value": {
            "assignment_id": assignment["assignment_id"], "revision": assignment["revision"]+1,
            "active": False, "boundary": boundary(1, 22)}}, at=22)
        confirm_control_change(self.store, adapter_journal_id=revoke["journal_id"], coordinator_id="coordinator", at=23)
        ended = finish_measurement(self.store, self.measurement["measurement_id"], coordinator_id="coordinator", boundary=boundary(1, 24), at=24)
        record = self.f.record({"type": "call_result", "call_id": call["call_id"], "result": 9}, at=25)
        reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator", at=26)
        plan = read_feedback_input(self.store, call["call_id"], record_id=record)
        self.assertEqual(plan["source"]["input"]["context"]["measurement_end"], ended["end"])
        row = admit_projection(self.store, plan, resolution={}, at=27)
        delivered = self.finish(row, 9, at=28)
        self.assertEqual(delivered["delivery"]["envelope"]["payload"]["measurement_id"], self.measurement["measurement_id"])
        # Later uncertainty remains recorded, but a closed actor receives no
        # newly acquired generic or business feedback.
        changed = {"call_id": call["call_id"], "status": "succeeded", "uncertainty": True,
                   "uncertain_about": ["effects"], "result_status": "available", "result": 9}
        status = self.f.record({"type": "call_status", "snapshot": changed}, at=30)
        reconcile_call_records(self.store, call["call_id"], [status], coordinator_id="coordinator", at=31)
        notice = read_feedback_input(self.store, call["call_id"], record_id=status)
        begin_candidate_close(self.store, self.f.f.candidate_run, at=32)
        self.assertIsNone(admit_projection(self.store, notice, at=33)["delivery"])
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["result"], 9)

    def test_actor_closing_after_admission_suppresses_late_computed_feedback(self):
        call = self.make_call(value="invalid")
        row = admit_projection(self.store, read_feedback_input(self.store, call["call_id"]), resolution={}, at=15)
        begin_candidate_close(self.store, self.f.f.candidate_run, at=16)
        result = self.finish(row, 0, at=17)
        self.assertEqual(result["output"], 0)
        self.assertIsNone(result["delivery"])
        self.assertEqual(read_call(self.store, call["call_id"]), call)


if __name__ == "__main__":
    unittest.main()
