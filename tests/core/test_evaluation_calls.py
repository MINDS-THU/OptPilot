"""Managed on_start call identity, immutable proofs and atomic outgoing intent."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import sqlite3
import unittest

import test_evaluation_measurements as measurement_fixture
from optpilot._evaluation_calls import (
    admit_value_submission, bind_call_arguments, prepare_call_submission, read_call, reject_unsubmitted_call,
)
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_measurements import bind_context_computation, request_measurement_close
from optpilot._evaluation_records import read_message_records, register_message_stream
from optpilot._evaluation_requests import accept_request, lookup_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._experiment_store import database, transaction
from optpilot.evaluation_ledger import admit_candidate, read_evaluation


class EvaluationCallsTest(unittest.TestCase):
    def setUp(self):
        self.fixture = measurement_fixture.EvaluationMeasurementTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.map_enabled = False
        self.decision = "choose"
        self.binding = "fixed"
        self.value = 2
        self.counter = 0
        self.open_measurement()

    def open_measurement(self):
        self.measurement = self.fixture.running()
        context = self.fixture.computation(self.measurement)
        self.measurement = bind_context_computation(self.store, self.measurement["measurement_id"], context,
                                                     coordinator_id="coordinator", at=11)
        self.actor = self.measurement["assignments"][0]["actor_run_id"]
        self.run = self.fixture.run
        self.task = self.fixture.task
        self.instance = self.fixture.instance
        self.evaluation = read_evaluation(self.store, self.run)["evaluation"]
        self.sender = "core-" + self.measurement["connection_id"]
        register_message_stream(self.store, connection_id=self.measurement["connection_id"], sender_id=self.sender,
                                coordinator_id="coordinator", at=11)

    def configure(self, *, value=2, mapped=False, arguments_schema=True, decision="choose", binding="fixed",
                  participant="participant", on_request=False, budget=None):
        f = self.fixture
        interface = f.save(measurement_fixture.document("EnvironmentInterface", {
            "operations": {"work": {"arguments_schema": arguments_schema, "result_schema": True, "call_mode": "both"}},
            "events": {"sensor": {"schema": True}},
        }), "call-interface")
        environment = f.fixture.save_environment("call-environment", interface=interface, mode="connect")
        task = deepcopy(f.task_doc)
        task["spec"]["environment_interface"] = interface
        item = task["spec"]["decisions"].pop("choose")
        item["value_schema"] = True
        item["call_mode"] = "both" if on_request else "proactive"
        if mapped:
            item["map"] = f.function
        task["spec"]["decisions"][decision] = item
        task_ref = f.save(task, "call-task")
        instance = deepcopy(f.instance_doc)
        instance["spec"]["task"] = task_ref
        instance_ref = f.save(instance, "call-instance")
        candidate = deepcopy(f.candidate_doc)
        implementation = candidate["spec"]["implementations"][0]
        implementation["task"] = task_ref
        fixed = implementation["bindings"].pop("fixed")
        fixed.update(decision=decision, value=deepcopy(value), invoke={"when": "on_request"} if on_request else {"when": "on_start", "operation": "work"})
        implementation["bindings"][binding] = fixed
        candidate_ref = f.save(candidate, "call-candidate")
        evaluation = deepcopy(f.evaluation_doc)
        evaluation["spec"].update(instances=[instance_ref], participants={participant: candidate_ref},
            assignments=[{"participant": participant, "instances": [instance_ref]}], environments={"lab": environment})
        if budget is not None:
            evaluation["spec"]["budget"] = budget
        version = f.save(evaluation, "calls-evaluation")
        f.run = f.fixture.launch("calls-run", version)
        f.procedure = read_evaluation(self.store, f.run)["procedure_run_id"]
        f.candidate_run = admit_candidate(self.store, f.run, participant, candidate_ref, task_ref, at=3)["id"]
        f.task, f.instance, f.candidate = task_ref, instance_ref, candidate_ref
        f.fixture.open("calls-connection", run=f.run, environment=environment)
        # Fixture methods always derive the actual connection/Environment.
        f.fixture.environment = environment
        original = f.request
        f.request = lambda **changes: original(**{"participant": participant, "connection_id": "calls-connection",
                                                 "submission_id": "calls-measurement-submission", **changes})
        self.map_enabled, self.decision, self.binding, self.value = mapped, decision, binding, deepcopy(value)
        self.open_measurement()

    def submission(self, **changes):
        value = {"type": "submit_value", "submission_id": "on-start:" + self.measurement["measurement_id"],
                 "measurement_id": self.measurement["measurement_id"], "decision": self.decision,
                 "operation": "work", "value": deepcopy(self.value)}
        value.update(changes)
        return value

    def call(self, submission=None, *, at=12):
        return admit_value_submission(self.store, self.actor, self.submission() if submission is None else submission,
                                      coordinator_id="coordinator", at=at)

    def compute(self, call, step, *, output=True, error=False, input_override=None, owner=None, pointer=None,
                purpose=None, cause_key=None, finished_at=14):
        escaped = self.decision.replace("~", "~0").replace("/", "~1")
        if step == "map":
            value = {"operation": call["operation"], "value": call["submission"]["value"], "request": None, "parameters": None}
            function = "/spec/decisions/" + escaped + "/map"
        elif step == "scope":
            value = {"operation": call["operation"], "arguments": call["arguments"], "request": None, "parameters": None}
            function = "/spec/decisions/" + escaped + "/arguments_scope"
        else:
            value = {"principal": call["principal"], "service": "submit_value",
                     "arguments": {key: item for key, item in call["submission"].items() if key != "type"}}
            function = "/spec/permissions"
        result = admit_computation(self.store, self.run, purpose=purpose or "call_" + step,
            owner_version=owner or (self.evaluation if step == "permissions" else self.task),
            function_pointer=pointer or function, cause_key=cause_key or "call:" + call["call_id"] + ":" + step,
            input=value if input_override is None else input_override, resolution={})
        kwargs = {"error": "observed failure"} if error else {"output": output}
        return finish_computation(self.store, result["computation_id"], at=finished_at, **kwargs)["computation_id"]

    def bind(self, call, **kwargs):
        return bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=13, **kwargs)

    def proofs(self, call):
        return {"scope_computation_id": self.compute(call, "scope"),
                "permissions_computation_id": self.compute(call, "permissions")}

    def prepare(self, call, proofs, **kwargs):
        return prepare_call_submission(self.store, call["call_id"], coordinator_id="coordinator", sender_id=self.sender,
                                        at=15, **proofs, **kwargs)

    def ready_call(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)
        return self.prepare(call, proofs), proofs

    def close_measurement(self):
        return request_measurement_close(self.store, self.measurement["measurement_id"], "procedure",
                                          coordinator_id="coordinator", at=16)

    def assert_no_intent(self, call):
        self.assertIsNone(read_call(self.store, call["call_id"])["adapter_journal_id"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_message_records WHERE payload_type='call'").fetchone()[0], 0)

    def test_raw_identity_precedes_mapping_and_exact_retry_survives_closing(self):
        call = self.call()
        self.assertEqual(call["state"], {"call_id": call["call_id"], "status": "submitted", "uncertainty": False,
                                         "uncertain_about": [], "result_status": "pending"})
        self.assertNotIn("arguments", call)
        self.assertEqual(call["principal"], {"role": "candidate", "run_id": self.actor, "participant": "participant",
                                             "binding": "fixed", "measurement_id": self.measurement["measurement_id"]})
        self.assertEqual(call["assignment_revision"], 1)
        self.close_measurement()
        self.assertEqual(self.call(at=1), call)
        self.assert_no_intent(call)

    def test_identity_conflict_commits_evidence_and_keeps_original(self):
        call = self.call()
        with self.assertRaises(IdentityConflict) as error:
            self.call(self.submission(value={"different": "raw input"}))
        self.assertEqual(read_call(self.store, call["call_id"]), call)
        with database(self.store) as db:
            issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (error.exception.issue_id,)).fetchone()
            self.assertEqual(read_json(db, issue["evidence_blob"])["call_id"], call["call_id"])

    def test_first_rejected_on_start_consumes_cause_and_new_id_cannot_repeat(self):
        first = self.call(self.submission(value=99))
        self.assertEqual(first["state"]["status"], "rejected")
        self.assertEqual(first["state"]["error"]["code"], "invalid_arguments")
        second = self.call(self.submission(submission_id="new-identity"))
        self.assertNotEqual(second["call_id"], first["call_id"])
        self.assertEqual(second["state"]["status"], "rejected")
        self.assertIn("already has", second["state"]["error"]["message"])
        self.assertEqual(self.call(self.submission(value=99)), first)
        self.assert_no_intent(second)

    def test_wrong_operation_and_reply_handle_are_rejected_without_intent(self):
        call = self.call(self.submission(operation="not-allowed"))
        self.assertEqual(call["operation"], "not-allowed")
        self.assertEqual(call["state"]["error"]["code"], "forbidden")
        self.assert_no_intent(call)

    def test_reply_handle_and_on_request_are_explicitly_unsupported(self):
        call = self.call(self.submission(reply_handle="opaque"))
        self.assertEqual(call["state"]["error"]["code"], "unsupported")
        self.assert_no_intent(call)
        self.configure(on_request=True)
        call = self.call()
        self.assertEqual(call["state"]["error"]["code"], "unsupported")
        self.assert_no_intent(call)

    def test_missing_context_and_inactive_controls_create_rejected_calls(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET context_computation_id=NULL WHERE measurement_id=?",
                       (self.measurement["measurement_id"],))
        call = self.call()
        self.assertEqual(call["state"]["error"]["code"], "forbidden")
        self.assert_no_intent(call)

    def test_other_actor_run_and_background_channels_cannot_own_submission(self):
        other = admit_candidate(self.store, self.run, "participant", self.fixture.candidate, self.task, at=3)
        actor = other["bindings"]["fixed"]
        with self.assertRaisesRegex(ValueError, "does not own"):
            admit_value_submission(self.store, actor, self.submission(), coordinator_id="coordinator", at=12)
        with self.assertRaisesRegex(ValueError, "program/background"):
            admit_value_submission(self.store, self.fixture.procedure, self.submission(), coordinator_id="coordinator", at=12)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_calls").fetchone()[0], 0)

    def assert_literal_arguments(self, value):
        self.configure(value=value)
        call = self.bind(self.call())
        self.assertIn("arguments", call)
        self.assertEqual(call["arguments"], value)
        self.assertIsNotNone(call["arguments_blob"])
        ready = self.prepare(call, self.proofs(call), system_time=0)
        journal = lookup_request(self.store, ready["adapter_journal_id"])
        self.assertEqual(journal["params"]["message"]["payload"]["arguments"], value)
        self.assertEqual(journal["params"]["message"]["system_time"], 0)

    def test_null_is_a_real_bound_argument(self):
        self.assert_literal_arguments(None)

    def test_zero_is_a_real_bound_argument(self):
        self.assert_literal_arguments(0)

    def test_empty_and_escaped_authored_keys_keep_exact_principal_and_pointer(self):
        self.configure(decision="/~", binding="", participant="")
        call, _ = self.ready_call()
        self.assertEqual(call["principal"]["participant"], "")
        self.assertEqual(call["principal"]["binding"], "")
        self.assertEqual(call["submission"]["decision"], "/~")
        self.assertIsNotNone(call["adapter_journal_id"])

    def test_map_output_is_bound_once_with_exact_inputs_and_owner(self):
        self.configure(value="recipe", mapped=True, arguments_schema={"type": "integer"})
        call = self.call()
        mapped = self.compute(call, "map", output=7, finished_at=12.5)
        bound = self.bind(call, map_computation_id=mapped)
        self.assertEqual(bound["arguments"], 7)
        self.assertEqual(self.bind(call, map_computation_id=mapped), bound)
        self.assertEqual(bind_call_arguments(self.store, call["call_id"], map_computation_id=mapped,
            coordinator_id="coordinator", at=0), bound)
        ready = self.prepare(bound, self.proofs(bound))
        marker = lookup_request(self.store, ready["adapter_journal_id"])["progress"]["call_submission"]
        self.assertEqual(marker["map_computation_id"], mapped)
        self.assertEqual(marker["message"]["payload"]["arguments"], 7)

    def test_invalid_map_result_preserves_actual_arguments_and_rejects(self):
        self.configure(value="recipe", mapped=True, arguments_schema={"type": "integer"})
        call = self.call()
        mapped = self.compute(call, "map", output=None, finished_at=12.5)
        result = self.bind(call, map_computation_id=mapped)
        self.assertIn("arguments", result)
        self.assertIsNone(result["arguments"])
        self.assertEqual(result["state"]["status"], "rejected")
        self.assert_no_intent(result)

    def test_map_failure_has_no_fabricated_arguments(self):
        self.configure(value="recipe", mapped=True)
        call = self.call()
        mapped = self.compute(call, "map", error=True, finished_at=12.5)
        result = self.bind(call, map_computation_id=mapped)
        self.assertNotIn("arguments", result)
        self.assertEqual(result["state"]["status"], "rejected")
        self.assertEqual(result["state"]["error"]["code"], "protocol_error")
        self.assert_no_intent(result)

    def test_foreign_or_changed_map_input_cannot_authorize_arguments(self):
        self.configure(mapped=True)
        call = self.call()
        mapped = self.compute(call, "map", output=7, input_override={"operation": "work", "value": 99, "request": None, "parameters": None}, finished_at=12.5)
        with self.assertRaisesRegex(ValueError, "exact input"):
            self.bind(call, map_computation_id=mapped)
        self.assertNotIn("arguments", read_call(self.store, call["call_id"]))
        self.assert_no_intent(call)

    def test_scope_false_is_rejected_without_permissions_or_adapter(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope", output=False)
        result = self.prepare(call, {"scope_computation_id": scope})
        self.assertEqual(result["state"]["status"], "rejected")
        self.assertEqual(result["state"]["error"]["code"], "forbidden")
        self.assert_no_intent(result)

    def test_scope_execution_failure_is_rejected_without_permissions_or_adapter(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope", error=True)
        result = self.prepare(call, {"scope_computation_id": scope})
        self.assertEqual(result["state"]["status"], "rejected")
        self.assertEqual(result["state"]["error"]["code"], "forbidden")
        self.assert_no_intent(result)

    def test_permission_execution_failure_never_creates_adapter_intent(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope")
        permission = self.compute(call, "permissions", error=True)
        result = self.prepare(call, {"scope_computation_id": scope, "permissions_computation_id": permission})
        self.assertEqual(result["state"]["status"], "rejected")
        self.assert_no_intent(result)

    def test_truthy_nonboolean_permission_is_not_authorization(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope")
        permission = self.compute(call, "permissions", output=1)
        result = self.prepare(call, {"scope_computation_id": scope, "permissions_computation_id": permission})
        self.assertEqual(result["state"]["status"], "rejected")
        self.assert_no_intent(result)

    def test_unfinished_scope_proof_retains_pending_call_without_inventing_rejection(self):
        call = self.bind(self.call())
        computation = admit_computation(self.store, self.run, purpose="call_scope", owner_version=self.task,
            function_pointer="/spec/decisions/choose/arguments_scope", cause_key="call:" + call["call_id"] + ":scope",
            input={"operation": "work", "arguments": 2, "request": None, "parameters": None}, resolution={})
        with self.assertRaisesRegex(ValueError, "not finished"):
            self.prepare(call, {"scope_computation_id": computation["computation_id"]})
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "submitted")
        self.assert_no_intent(call)

    def test_permissions_requires_exact_principal_and_raw_arguments_excluding_only_type(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope")
        permission = self.compute(call, "permissions", input_override={"principal": call["principal"], "service": "submit_value", "arguments": call["submission"]})
        with self.assertRaisesRegex(ValueError, "exact input"):
            self.prepare(call, {"scope_computation_id": scope, "permissions_computation_id": permission})
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "submitted")
        self.assert_no_intent(call)

    def test_saved_intent_is_atomic_and_exact_retry_after_closing_does_not_duplicate(self):
        ready, proofs = self.ready_call()
        journal = lookup_request(self.store, ready["adapter_journal_id"])
        marker = journal["progress"]["call_submission"]
        self.assertEqual(journal["method"], "submit_call")
        self.assertEqual(journal["params"]["assignment_id"], ready["assignment_id"])
        self.assertEqual(journal["params"]["revision"], 1)
        self.assertEqual(marker["call_id"], ready["call_id"])
        self.assertEqual(marker["arguments_blob"], ready["arguments_blob"])
        self.assertIsNone(journal["terminal"])
        records = read_message_records(self.store, ready["system_id"])
        self.assertEqual([item["record_id"] for item in records], ready["record_ids"])
        self.assertEqual(records[0]["wall_time"], 15)
        self.assertEqual(records[0]["position"], 1)
        self.close_measurement()
        retry = self.prepare(ready, proofs)
        self.assertEqual(retry, ready)
        self.assertEqual(read_message_records(self.store, ready["system_id"]), records)

    def test_new_identity_cannot_repeat_an_already_prepared_on_start_effect(self):
        ready, _ = self.ready_call()
        repeated = self.call(self.submission(submission_id="another-id"), at=16)
        self.assertEqual(repeated["state"]["status"], "rejected")
        self.assertIsNone(repeated["adapter_journal_id"])
        self.assertEqual(len(read_message_records(self.store, ready["system_id"])), 1)

    def test_adapter_echo_reuses_outgoing_record_identity_and_first_time(self):
        ready, _ = self.ready_call()
        journal = lookup_request(self.store, ready["adapter_journal_id"])
        records = read_message_records(self.store, ready["system_id"])
        poll = self.fixture.fixture.poll([journal["params"]["message"]], position=1, run=self.run, at=16)
        receipt = self.fixture.fixture.ingest(poll, at=17)
        self.assertEqual(receipt["record_ids"], ready["record_ids"])
        self.assertEqual(read_message_records(self.store, ready["system_id"]), records)

    def test_new_intent_after_control_change_is_rejected_at_captured_revision(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)
        self.close_measurement()
        result = prepare_call_submission(self.store, call["call_id"], coordinator_id="coordinator", sender_id=self.sender,
                                         at=17, **proofs)
        self.assertEqual(result["assignment_revision"], 1)
        self.assertEqual(result["state"]["error"]["code"], "reply_permission_revoked")
        self.assert_no_intent(result)

    def test_outgoing_sender_is_owned_and_marker_is_reserved(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)
        with self.assertRaisesRegex(ValueError, "registered"):
            prepare_call_submission(self.store, call["call_id"], coordinator_id="coordinator", sender_id="unregistered", at=15, **proofs)
        ready = self.prepare(call, proofs)
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, ready["adapter_journal_id"], {"call_submission": {"forged": True}})
        with self.assertRaises(IdentityConflict):
            self.prepare(call, proofs, system_time=0)

    def test_outgoing_journal_failure_rolls_back_message_counters_and_call_link(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)
        with database(self.store) as db, transaction(db):
            db.execute("""CREATE TRIGGER fail_call_journal BEFORE INSERT ON evaluation_requests
                          WHEN NEW.method='submit_call' BEGIN SELECT RAISE(ABORT, 'injected journal failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.prepare(call, proofs)
        self.assert_no_intent(call)
        with database(self.store) as db, transaction(db):
            self.assertEqual(db.execute("SELECT last_processed_sequence FROM evaluation_message_streams WHERE sender_id=?", (self.sender,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT last_position FROM evaluation_systems WHERE system_id='system'").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_call_journal")
        self.assertEqual(self.prepare(call, proofs)["state"]["status"], "submitted")

    def test_preoccupied_adapter_request_id_commits_conflict_without_partial_intent(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)
        unrelated = accept_request(self.store, channel="adapter", scope_id="", request_id="call:" + call["call_id"] + ":submit",
            method="inspect_call", params={"connection_id": call["connection_id"], "call_id": call["call_id"]},
            environment_version=call["environment_version"], connection_id=call["connection_id"], at=14)
        with self.assertRaises(IdentityConflict) as error:
            self.prepare(call, proofs)
        self.assertEqual(lookup_request(self.store, unrelated["journal_id"]), unrelated)
        self.assert_no_intent(call)
        with database(self.store) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM evaluation_evidence_issues WHERE issue_id=?", (error.exception.issue_id,)).fetchone())
            self.assertEqual(db.execute("SELECT last_processed_sequence FROM evaluation_message_streams WHERE sender_id=?", (self.sender,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT last_position FROM evaluation_systems WHERE system_id='system'").fetchone()[0], 0)

    def test_concurrent_identity_and_intent_have_one_call_message_and_journal(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            calls = list(pool.map(lambda _: self.call(), range(4)))
        self.assertTrue(all(item == calls[0] for item in calls))
        call = self.bind(calls[0])
        proofs = self.proofs(call)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ready = list(pool.map(lambda _: self.prepare(call, proofs), range(4)))
        self.assertTrue(all(item == ready[0] for item in ready))
        self.assertEqual(len(read_message_records(self.store, call["system_id"])), 1)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'").fetchone()[0], 1)

    def test_call_and_proof_times_cannot_precede_prerequisites(self):
        with self.assertRaisesRegex(ValueError, "prerequisites"):
            self.call(at=10)
        call = self.bind(self.call())
        scope = self.compute(call, "scope", finished_at=11)
        permission = self.compute(call, "permissions")
        with self.assertRaisesRegex(ValueError, "timestamps"):
            self.prepare(call, {"scope_computation_id": scope, "permissions_computation_id": permission})
        self.assert_no_intent(call)

    def test_cleanup_rejects_unprepared_bound_call_after_measurement_closes(self):
        call = self.bind(self.call())
        scope = self.compute(call, "scope")
        permission = admit_computation(self.store, self.run, purpose="call_permissions", owner_version=self.evaluation,
            function_pointer="/spec/permissions", cause_key="call:" + call["call_id"] + ":permissions",
            input={"principal": call["principal"], "service": "submit_value",
                   "arguments": {key: value for key, value in call["submission"].items() if key != "type"}}, resolution={})
        self.close_measurement()
        result = reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=17)
        self.assertEqual(result["state"]["status"], "rejected")
        self.assertEqual(result["state"]["error"]["code"], "reply_permission_revoked")
        self.assertFalse(result["state"]["uncertainty"])
        self.assertEqual(result["state"]["result_status"], "unavailable")
        self.assertEqual(result["submission"], call["submission"])
        self.assertEqual(result["arguments_blob"], call["arguments_blob"])
        self.assertEqual(reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=0), result)
        self.assert_no_intent(result)
        with database(self.store) as db:
            self.assertIsNotNone(db.execute("SELECT finished_at FROM evaluation_computations WHERE computation_id=?", (scope,)).fetchone()[0])
            self.assertIsNone(db.execute("SELECT finished_at FROM evaluation_computations WHERE computation_id=?",
                                         (permission["computation_id"],)).fetchone()[0])

    def test_cleanup_requires_real_closure_and_checks_its_time(self):
        call = self.call()
        with self.assertRaisesRegex(ValueError, "still available"):
            reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=14)
        begin_candidate_close(self.store, self.measurement["candidate_run_id"], at=16)
        with self.assertRaisesRegex(ValueError, "closure facts"):
            reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=15)
        self.assertEqual(read_call(self.store, call["call_id"]), call)
        rejected = reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=17)
        self.assertIn("Candidate binding run", rejected["state"]["error"]["message"])
        self.assert_no_intent(rejected)

    def test_cleanup_does_not_convert_pending_control_to_confirmed_closure(self):
        call = self.call()
        self.fixture.control(self.measurement, False, result=False)
        with self.assertRaisesRegex(ValueError, "temporary unavailability"):
            reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=16)
        self.assertEqual(read_call(self.store, call["call_id"]), call)

    def test_cleanup_preserves_prepared_call_and_existing_terminal_snapshot(self):
        ready, _ = self.ready_call()
        original = lookup_request(self.store, ready["adapter_journal_id"])
        self.close_measurement()
        self.assertEqual(reject_unsubmitted_call(self.store, ready["call_id"], coordinator_id="coordinator", at=0), ready)
        self.assertEqual(lookup_request(self.store, ready["adapter_journal_id"]), original)
        rejected = self.call(self.submission(submission_id="another", value=99), at=17)
        self.assertEqual(reject_unsubmitted_call(self.store, rejected["call_id"], coordinator_id="coordinator", at=0), rejected)

    def test_cleanup_requires_coordinator_and_uncorrupted_original_intent_authority(self):
        call = self.call()
        self.close_measurement()
        with self.assertRaises(ValueError):
            reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="another", at=17)
        accept_request(self.store, channel="adapter", scope_id="", request_id="call:" + call["call_id"] + ":submit",
            method="inspect_call", params={"connection_id": call["connection_id"], "call_id": call["call_id"]},
            environment_version=call["environment_version"], connection_id=call["connection_id"], at=16)
        with self.assertRaisesRegex(ValueError, "protected submission receipt"):
            reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=17)
        self.assertEqual(read_call(self.store, call["call_id"]), call)

    def test_cleanup_and_intent_creation_are_mutually_exclusive(self):
        call = self.bind(self.call())
        proofs = self.proofs(call)

        def close_and_reject():
            self.close_measurement()
            return reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=18)

        with ThreadPoolExecutor(max_workers=2) as pool:
            prepared = pool.submit(prepare_call_submission, self.store, call["call_id"], coordinator_id="coordinator",
                                   sender_id=self.sender, at=17, **proofs)
            cleanup = pool.submit(close_and_reject)
            prepared.result()
            cleanup.result()
        result = read_call(self.store, call["call_id"])
        if result["adapter_journal_id"] is None:
            self.assertEqual(result["state"]["status"], "rejected")
            self.assert_no_intent(result)
        else:
            self.assertEqual(result["state"]["status"], "submitted")
            self.assertEqual(len(result["record_ids"]), 1)


if __name__ == "__main__":
    unittest.main()
