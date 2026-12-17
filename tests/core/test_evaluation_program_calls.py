"""Recorded ProgramBinding submissions and exact call proofs, without processes.

The fixture supplies explicit computation observations to the real ledger.
Actual Candidate containers and transport are verified separately.
"""

import unittest

import test_evaluation_system_requests as fixtures
from optpilot._evaluation_calls import (
    _get_call, _request_data, admit_program_submission, bind_call_arguments,
    prepare_call_submission, read_call, reject_unsubmitted_call,
)
from optpilot._evaluation_computations import admit_computation, computation_measurement_ids, finish_computation
from optpilot._evaluation_program_messages import record_program_message
from optpilot._evaluation_records import register_message_stream
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_system_requests import ingest_system_request
from optpilot._experiment_store import database
from optpilot.evaluation_ledger import read_evaluation


class EvaluationProgramCallsTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationSystemRequestsTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor
        self.measurement = self.f.measurement
        self.sequence = 0
        register_message_stream(self.store, connection_id="interactive-connection", sender_id="program-core",
                                coordinator_id="coordinator", at=12)

    def receive(self, *, submission_id="s1", value=2, at=16, **changes):
        self.sequence += 1
        payload = {"type": "submit_value", "submission_id": submission_id,
                   "measurement_id": self.measurement["measurement_id"], "decision": "choose",
                   "operation": "work", "value": value, **changes}
        envelope = {"message_id": "output-" + str(self.sequence), "sequence": self.sequence, "payload": payload}
        record_program_message(self.store, self.actor, "inbound", envelope, at=at)
        return envelope

    def admit(self, envelope, *, at=17):
        return admit_program_submission(self.store, self.actor, envelope["message_id"], coordinator_id="coordinator", at=at)

    def handle(self, identity="r1", *, data=17, at=13):
        self.f.request(identity, data=data, at=at)
        self.f.assign(identity)
        return self.f.handle(identity)["handle"]

    def request_data(self, call):
        with database(self.store) as db:
            return _request_data(db, _get_call(db, call["call_id"]))

    def proof(self, call, *, purpose="scope", request=None, output=True, at=19):
        evaluation = read_evaluation(self.store, self.f.f.run)["evaluation"]
        if purpose == "scope":
            owner, pointer = self.f.f.task, "/spec/decisions/choose/arguments_scope"
            value = {"operation": call["operation"], "arguments": call["arguments"],
                     "request": request, "parameters": self.f.f.instance_doc["spec"]["parameters"]}
        else:
            owner, pointer = evaluation, "/spec/permissions"
            value = {"principal": call["principal"], "service": "submit_value",
                     "arguments": {key: item for key, item in call["submission"].items() if key != "type"}}
        computation = admit_computation(self.store, self.f.f.run, purpose="call_" + purpose,
            owner_version=owner, function_pointer=pointer, cause_key="call:" + call["call_id"] + ":" + purpose,
            input=value, resolution={})
        return finish_computation(self.store, computation["computation_id"], output=output, at=at)

    def prepare(self, call, *, request=None, at=22):
        call = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=18)
        scope = self.proof(call, request=request)
        permission = self.proof(call, purpose="permissions", at=20)
        self.assertEqual(computation_measurement_ids(self.store, scope["computation_id"]), [call["measurement_id"]])
        return prepare_call_submission(self.store, call["call_id"], scope_computation_id=scope["computation_id"],
            permissions_computation_id=permission["computation_id"], coordinator_id="coordinator", sender_id="program-core", at=at)

    def test_interleaved_requests_prepare_their_own_original_data_and_request_ids(self):
        first = self.handle("J17", data=17)
        second = self.handle("J18", data=18)
        b = self.admit(self.receive(submission_id="second", reply_handle=second))
        a = self.admit(self.receive(submission_id="first", reply_handle=first))
        self.assertEqual(self.request_data(a), {"data": 17})
        self.assertEqual(self.request_data(b), {"data": 18})
        for call, expected in ((b, 18), (a, 17)):
            checked = self.prepare(call, request={"data": expected})
            journal = lookup_request(self.store, checked["adapter_journal_id"])
            self.assertEqual(journal["params"]["message"]["payload"]["request_id"], call["request_id"])
            self.assertEqual(journal["params"]["message"]["payload"]["arguments"], 2)
        self.assertNotEqual(a["call_id"], b["call_id"])

    def test_proactive_program_can_submit_distinct_values_with_no_request(self):
        first = self.admit(self.receive(value=2))
        second = self.admit(self.receive(submission_id="s2", value=3))
        self.assertEqual(first["state"]["status"], "submitted")
        self.assertEqual(second["state"]["status"], "submitted")
        self.assertIsNone(self.request_data(first))
        checked = self.prepare(first)
        self.assertNotIn("request_id", lookup_request(self.store, checked["adapter_journal_id"])["params"]["message"]["payload"])

    def test_unknown_or_wrong_operation_handle_is_durably_rejected_without_intent(self):
        handle = self.handle()
        for payload in ({"reply_handle": "unknown"}, {"reply_handle": handle, "operation": "another"}):
            call = self.admit(self.receive(submission_id="s" + str(self.sequence), **payload))
            self.assertEqual(call["state"]["status"], "rejected")
            self.assertEqual(call["state"]["error"]["code"], "forbidden")
            self.assertIsNone(call["adapter_journal_id"])

    def test_original_submission_replays_after_request_closure_but_new_id_is_rejected(self):
        handle = self.handle()
        original_message = self.receive(reply_handle=handle)
        original = self.admit(original_message)
        record = self.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=30)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=30)
        self.assertEqual(self.admit(original_message, at=31), original)
        self.assertEqual(self.admit(original_message, at=0), original)
        rejected = self.admit(self.receive(submission_id="s2", reply_handle=handle, at=31), at=32)
        self.assertEqual(rejected["state"]["error"]["code"], "request_closed")
        self.assertEqual(rejected["request_id"], "r1")
        self.assertEqual(self.request_data(original), {"data": 17})

    def test_new_envelope_cannot_change_an_existing_submission_identity(self):
        original = self.admit(self.receive(value=2))
        conflicting = self.receive(value=3)
        with self.assertRaises(IdentityConflict) as caught:
            self.admit(conflicting)
        self.assertIsNotNone(caught.exception.issue_id)
        self.assertEqual(read_call(self.store, original["call_id"]), original)

    def test_scope_for_different_request_data_cannot_authorize_original_call(self):
        call = self.admit(self.receive(reply_handle=self.handle(data=17)))
        call = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=18)
        scope = self.proof(call, request={"data": 18})
        permission = self.proof(call, purpose="permissions", at=20)
        with self.assertRaisesRegex(ValueError, "exact input"):
            prepare_call_submission(self.store, call["call_id"], scope_computation_id=scope["computation_id"],
                permissions_computation_id=permission["computation_id"], coordinator_id="coordinator", sender_id="program-core", at=22)
        self.assertIsNone(read_call(self.store, call["call_id"])["adapter_journal_id"])

    def test_closure_after_mapping_prevents_fresh_adapter_intent(self):
        call = self.admit(self.receive(reply_handle=self.handle()))
        call = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=18)
        scope = self.proof(call, request={"data": 17})
        permission = self.proof(call, purpose="permissions", at=20)
        record = self.f.record({"type": "request_closed", "request_id": "r1", "reason": "withdrawn"}, at=21)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=21)
        rejected = prepare_call_submission(self.store, call["call_id"], scope_computation_id=scope["computation_id"],
            permissions_computation_id=permission["computation_id"], coordinator_id="coordinator", sender_id="program-core", at=22)
        self.assertEqual(rejected["state"]["error"]["code"], "request_closed")
        self.assertIsNone(rejected["adapter_journal_id"])

    def test_closed_reply_authority_settles_unmapped_local_call_without_functions(self):
        call = self.admit(self.receive(reply_handle=self.handle()))
        record = self.f.record({"type": "request_closed", "request_id": "r1", "reason": "withdrawn"}, at=21)
        ingest_system_request(self.store, record, coordinator_id="coordinator", at=21)
        rejected = reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=22)
        self.assertEqual(rejected["state"]["error"]["code"], "request_closed")
        self.assertIsNone(rejected["arguments_blob"])
        self.assertIsNone(rejected["adapter_journal_id"])
        self.assertEqual(reject_unsubmitted_call(self.store, call["call_id"], coordinator_id="coordinator", at=0), rejected)


if __name__ == "__main__":
    unittest.main()
