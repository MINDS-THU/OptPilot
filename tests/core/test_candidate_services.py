"""Real-ledger Candidate services with explicit permission/transport doubles.

No physical backend or installed runtime claim is made by this test module.
"""

from concurrent.futures import ThreadPoolExecutor
import os
import time
import unittest
from unittest.mock import patch

import test_evaluation_program_calls as calls_fixture
import test_evaluation_system_requests as request_fixture
from test_function_runtime import BackendDouble, raw_output
import optpilot._candidate_services as services
from optpilot._candidate_delivery import authorized_program_input
from optpilot._evaluation_call_updates import reconcile_call_records
from optpilot._evaluation_calls import bind_call_arguments, prepare_call_submission, read_call
from optpilot._evaluation_computations import admit_computation, computation_measurement_ids, finish_computation, read_computation
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._evaluation_program_messages import append_program_message, read_program_messages, record_program_message
from optpilot._evaluation_projections import admit_projection, read_feedback_input
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_system_requests import ingest_system_request
from optpilot._experiment_store import database
from optpilot.evaluation_ledger import admit_candidate, read_evaluation
from optpilot.function_runtime import run_computation
from optpilot.sdk.protocol import error_result


@unittest.skipUnless(os.name == "posix", "Candidate service gateway requires POSIX flock")
class CandidateServicesTest(unittest.TestCase):
    def setUp(self):
        self.f = calls_fixture.EvaluationProgramCallsTest()
        original = request_fixture.admit_evaluation

        def admit(store, run_id, **kwargs):
            fixture = self.f.f.f
            self.backend = BackendDouble(fixture)
            self.backend.output = raw_output("true")
            self.resolution = services.candidate_service_resolution(store,
                evaluation_version=read_evaluation(store, run_id)["evaluation"],
                environment_version=fixture.fixture.environment, permission_backend=self.backend)
            kwargs["resolution"] = {"candidate_services": self.resolution}
            fixture.fixture.description["cancel_call"] = True
            return original(store, run_id, **kwargs)

        with patch.object(request_fixture, "admit_evaluation", admit):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor
        self.run = self.f.f.f.run
        self.gateway = services.CandidateServiceGateway(self.store, self.run, self.backend, coordinator_id="coordinator")

    def message(self, payload, *, actor=None, message_id=None):
        actor = actor or self.actor
        if actor == self.actor:
            self.f.sequence += 1
            sequence = self.f.sequence
        else:
            sequence = len(read_program_messages(self.store, actor, direction="inbound")) + 1
        envelope = {"message_id": message_id or "service-message-" + str(sequence), "sequence": sequence, "payload": payload}
        record_program_message(self.store, actor, "inbound", envelope)
        return envelope["message_id"]

    def call(self, *, physical=True, name="s1"):
        call = self.f.admit(self.f.receive(submission_id=name, value=2 if physical else "invalid", at=16 if physical else time.time()),
                            at=17 if physical else None)
        return self.f.prepare(call) if physical else call

    def query(self, call, identity="q"):
        return self.message({"type": "query_call", "query_id": identity, "call_id": call["call_id"]})

    def cancel(self, call, identity="c"):
        return self.message({"type": "cancel_call", "cancel_id": identity, "call_id": call["call_id"]})

    def advance(self, message):
        return self.gateway.advance(self.actor, message)

    def snapshot(self, call, *, status="running", **changes):
        value = {"call_id": call["call_id"], "status": status, "uncertainty": False,
                 "uncertain_about": [], "result_status": "pending"}
        if status in ("rejected", "failed", "cancelled"):
            value["result_status"] = "unavailable"
        value.update(changes)
        return value

    def respond(self, pending, value, *, outcome="ok"):
        result = {"outcome": outcome, "value": value}
        if outcome != "ok":
            result["error"] = {"code": "reported", "message": "Confirmed facts despite method outcome.", "details": None}
        reconcile_request(self.store, pending["adapter_journal_id"], result)

    def journals(self, channel="candidate_service"):
        with database(self.store) as db:
            return [lookup_request(self.store, row[0]) for row in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE channel=?", (channel,))]

    def proof_input(self, result):
        record = lookup_request(self.store, result["journal_id"])
        computation = record["progress"]["candidate_service"]["permissions_computation_id"]
        return read_computation(self.store, computation)["input"]

    def close_actor(self):
        return begin_candidate_close(self.store, self.f.f.f.candidate_run)

    def test_query_persists_permission_and_native_identity_then_safe_frozen_reply(self):
        call = self.call()
        message = self.query(call)
        pending = self.advance(message)
        self.assertIsNone(pending["terminal"])
        self.assertIsNone(pending["delivery"])
        native = lookup_request(self.store, pending["adapter_journal_id"])
        self.assertEqual(native["method"], "inspect_call")
        self.assertEqual(native["parent_journal_id"], pending["journal_id"])
        self.assertEqual(native["params"], {"call_id": call["call_id"], "connection_id": "interactive-connection"})
        self.assertEqual(self.proof_input(pending), {"principal": {"role": "candidate", "run_id": self.actor,
            "participant": "participant", "binding": "program", "measurement_id": call["measurement_id"]},
            "service": "query_call", "arguments": {"query_id": "q", "call_id": call["call_id"]}})
        self.respond(pending, self.snapshot(call, status="succeeded", result_status="available", result=0))
        complete = self.advance(message)
        self.assertEqual(complete["delivery"]["envelope"]["payload"], {"type": "call_query", "query_id": "q",
            "call_id": call["call_id"], "status": "succeeded", "uncertainty": False, "result_status": "available"})
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["result"], 0)
        self.close_actor()
        offline = services.CandidateServiceGateway(self.store, self.run, None, coordinator_id="coordinator")
        self.assertEqual(offline.advance(self.actor, message), complete)
        self.assertIsNone(authorized_program_input(self.store, self.actor, complete["delivery"]["message_id"]))
        self.assertEqual(len(self.backend.effects), 1)

    def test_business_id_retries_new_envelope_and_conflict_preserves_original(self):
        call = self.call(physical=False)
        first = self.advance(self.query(call))
        self.assertEqual(self.advance(self.query(call)), first)
        other = self.call(physical=False, name="other")
        with self.assertRaises(IdentityConflict) as error:
            self.advance(self.query(other))
        self.assertIsNotNone(error.exception.issue_id)
        self.assertEqual(len(self.journals()), 1)
        self.assertEqual(len(self.backend.effects), 1)

    def test_cancel_unknown_never_reports_false_and_recovers_parent_native_id(self):
        call = self.call()
        message = self.cancel(call, "client-cancel")
        pending = self.advance(message)
        native = lookup_request(self.store, pending["adapter_journal_id"])
        self.assertEqual(native["params"]["cancel_id"], "candidate-cancel:" + pending["journal_id"])
        self.assertEqual(native["parent_journal_id"], pending["journal_id"])
        reconcile_request(self.store, native["journal_id"], error_result("unconfirmed", "lost", "Reply lost."))
        repeated = self.advance(message)
        self.assertIsNone(repeated["delivery"])
        self.assertIsNone(repeated["terminal"])
        self.assertEqual(repeated["adapter_journal_id"], native["journal_id"])
        self.respond(pending, {"accepted": True, "snapshot": self.snapshot(call)}, outcome="failed")
        complete = self.advance(message)
        self.assertEqual(complete["delivery"]["envelope"]["payload"], {
            "type": "cancel_received", "cancel_id": "client-cancel", "call_id": call["call_id"], "accepted": True})
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "running")
        self.assertEqual(len(self.backend.effects), 1)

    def test_native_terminal_failure_closes_service_without_fabricating_ack_or_call_state(self):
        call = self.call()
        message = self.cancel(call)
        pending = self.advance(message)
        reconcile_request(self.store, pending["adapter_journal_id"], error_result("failed", "unknown", "No confirmed acknowledgement."))
        repeated = self.advance(message)
        self.assertEqual(repeated["terminal"]["outcome"], "failed")
        self.assertEqual(repeated["terminal"]["error"]["details"]["adapter_journal_id"], pending["adapter_journal_id"])
        self.assertEqual(repeated["delivery"]["envelope"]["payload"], {"type": "interface_error",
            "related_message_id": message, "code": "unsupported"})
        self.assertEqual(repeated["adapter_journal_id"], pending["adapter_journal_id"])
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "submitted")
        record = self.f.f.record({"type": "call_result", "call_id": call["call_id"], "result": 4}, at=time.time())
        reconciled = reconcile_call_records(self.store, call["call_id"], [record], coordinator_id="coordinator")
        self.assertEqual(reconciled["state"]["status"], "succeeded")
        self.assertEqual(reconciled["state"]["result"], 4)
        self.assertEqual(self.advance(message), repeated)

    def test_malformed_terminal_native_value_fails_service_once_without_query_or_cancel_ack(self):
        call = self.call()
        for method in ("query", "cancel"):
            with self.subTest(method=method):
                message = self.query(call) if method == "query" else self.cancel(call)
                pending = self.advance(message)
                reconcile_request(self.store, pending["adapter_journal_id"], {"outcome": "ok", "value": {"not": "a snapshot"}})
                failed = self.advance(message)
                self.assertEqual(failed["terminal"]["outcome"], "failed")
                self.assertEqual(failed["delivery"]["envelope"]["payload"]["type"], "interface_error")
                self.assertNotIn("value", failed["delivery"]["envelope"]["payload"])
                self.assertEqual(self.advance(message), failed)
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "submitted")

    def test_cancel_before_native_intent_is_atomic_terminal_and_late_proofs_cannot_dispatch(self):
        call = self.f.admit(self.f.receive())
        call = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator", at=18)
        computation = admit_computation(self.store, self.run, purpose="call_scope", owner_version=self.f.f.f.task,
            function_pointer="/spec/decisions/choose/arguments_scope", cause_key="call:" + call["call_id"] + ":scope",
            input={"operation": "work", "arguments": 2, "request": None, "parameters": None}, resolution={})
        message = self.cancel(call)
        result = self.advance(message)
        self.assertEqual(result["delivery"]["envelope"]["payload"]["accepted"], True)
        cancelled = read_call(self.store, call["call_id"])
        self.assertEqual(cancelled["state"]["status"], "cancelled")
        self.assertEqual(cancelled["state"]["result_status"], "unavailable")
        self.assertIsNone(cancelled["adapter_journal_id"])
        self.assertIsNone(result["adapter_journal_id"])
        self.assertIsNone(read_computation(self.store, computation["computation_id"])["finished_at"])
        finish_computation(self.store, computation["computation_id"], output=True)
        self.assertEqual(bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator"), cancelled)
        self.assertEqual(prepare_call_submission(self.store, call["call_id"], coordinator_id="coordinator", sender_id="program-core",
            scope_computation_id=computation["computation_id"], permissions_computation_id="not-needed"), cancelled)
        plan = read_feedback_input(self.store, call["call_id"])
        self.assertEqual(plan["cause"]["trigger"]["kind"], "local_cancellation")
        self.assertEqual(plan["cause"]["trigger"]["candidate_service_journal_id"], result["journal_id"])
        feedback = admit_projection(self.store, plan)
        self.assertEqual(feedback["delivery"]["envelope"]["payload"]["status"], "cancelled")
        self.assertEqual(feedback["delivery"]["envelope"]["payload"]["category"], "terminal")

    def test_local_cancel_crash_after_proof_recovers_ack_after_actor_closure(self):
        call = self.f.admit(self.f.receive())
        message = self.cancel(call)
        with patch.object(self.gateway, "_finish", side_effect=RuntimeError("lost local acknowledgement")):
            with self.assertRaisesRegex(RuntimeError, "lost local"):
                self.advance(message)
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "cancelled")
        journal = self.journals()[0]
        self.assertIsNone(journal["terminal"])
        self.assertIsNotNone(journal["progress"]["candidate_service"]["local_cancellation"])
        self.close_actor()
        recovered = services.CandidateServiceGateway(self.store, self.run, None, coordinator_id="coordinator").advance(self.actor, message)
        self.assertEqual(recovered["terminal"]["value"]["accepted"], True)
        self.assertTrue(recovered["suppressed"])
        self.assertIsNone(recovered["adapter_journal_id"])
        self.assertEqual(len(self.backend.effects), 1)

    def test_native_preparation_wins_local_cancel_race_without_losing_original_intent(self):
        call = self.f.admit(self.f.receive())
        message = self.cancel(call)
        original = self.gateway._cancel_local

        def prepare_then_cancel(*args):
            bound = bind_call_arguments(self.store, call["call_id"], coordinator_id="coordinator")
            scope = self.f.proof(bound, at=time.time())
            permission = self.f.proof(bound, purpose="permissions", at=time.time())
            prepare_call_submission(self.store, call["call_id"], scope_computation_id=scope["computation_id"],
                permissions_computation_id=permission["computation_id"], coordinator_id="coordinator", sender_id="program-core")
            return original(*args)

        with patch.object(self.gateway, "_cancel_local", prepare_then_cancel):
            pending = self.advance(message)
        self.assertIsNotNone(pending["adapter_journal_id"])
        self.assertEqual(lookup_request(self.store, pending["adapter_journal_id"])["method"], "cancel_call")
        journal = lookup_request(self.store, pending["journal_id"])
        self.assertIsNone(journal["progress"]["candidate_service"]["local_cancellation"])
        self.assertIsNotNone(read_call(self.store, call["call_id"])["adapter_journal_id"])

    def test_unproven_cancelled_state_cannot_become_business_feedback(self):
        call = self.f.admit(self.f.receive())
        with database(self.store) as db:
            db.execute("UPDATE evaluation_calls SET state_json=? WHERE call_id=?", (services.encode(self.snapshot(call, status="cancelled")), call["call_id"]))
            db.commit()
        with self.assertRaisesRegex(ValueError, "protected original proof"):
            read_feedback_input(self.store, call["call_id"])

    def test_false_nonboolean_and_failed_permission_cannot_stage_native_intent(self):
        call = self.call()
        for index, value in enumerate(("false", "0", "null", "invalid JSON")):
            self.backend.output = raw_output(value)
            denied = self.advance(self.query(call, str(index)))
            self.assertEqual(denied["terminal"]["outcome"], "rejected")
            self.assertEqual(denied["delivery"]["envelope"]["payload"]["code"], "forbidden")
            self.assertIsNone(denied["adapter_journal_id"])

    def test_pending_permission_same_execution_then_close_prevents_native_work(self):
        call = self.call()
        message = self.cancel(call)
        self.backend.state, self.backend.result_status = "running", "pending"
        pending = self.advance(message)
        self.assertIsNone(pending["adapter_journal_id"])
        self.assertEqual(len(self.backend.effects), 1)
        self.close_actor()
        self.backend.state, self.backend.result_status = "succeeded", "available"
        denied = self.advance(message)
        self.assertEqual(denied["terminal"]["outcome"], "rejected")
        self.assertIsNone(denied["adapter_journal_id"])
        self.assertIsNone(denied["delivery"])

    def test_existing_native_cancellation_reconciles_after_actor_close_without_delivery(self):
        call = self.call()
        message = self.cancel(call)
        pending = self.advance(message)
        self.close_actor()
        self.respond(pending, {"accepted": True, "snapshot": self.snapshot(call, status="cancelled")})
        complete = self.advance(message)
        self.assertEqual(complete["terminal"]["outcome"], "ok")
        self.assertTrue(complete["suppressed"])
        self.assertIsNone(complete["delivery"])
        self.assertEqual(read_call(self.store, call["call_id"])["state"]["status"], "cancelled")

    def test_ended_measurement_still_allows_own_retained_call_query(self):
        fixture = self.f.f.f
        fixture.close(self.f.measurement)
        fixture.confirm(fixture.control(self.f.measurement, False))
        fixture.finish(self.f.measurement)
        call = self.call(physical=False)
        complete = self.advance(self.query(call))
        self.assertEqual(complete["terminal"]["outcome"], "ok")
        self.assertEqual(self.proof_input(complete)["principal"]["measurement_id"], call["measurement_id"])
        measurement = read_measurement(self.store, call["measurement_id"])
        self.assertEqual(measurement["status"], "completed")
        self.assertTrue(measurement["execution_use"])
        self.assertTrue(all(item["start"]["wall_time"] >= measurement["end"]["wall_time"] and item["end"] is not None
                            for item in measurement["execution_use"]))

    def test_permission_measurement_link_requires_original_journal_input_and_proof(self):
        result = self.advance(self.query(self.call(physical=False)))
        journal = lookup_request(self.store, result["journal_id"])
        computation_id = journal["progress"]["candidate_service"]["permissions_computation_id"]
        self.assertEqual(computation_measurement_ids(self.store, computation_id), [self.f.measurement["measurement_id"]])
        original = read_computation(self.store, computation_id)
        forged = admit_computation(self.store, self.run, purpose="permissions", owner_version=original["owner_version"],
            function_pointer="/spec/permissions", cause_key="candidate-service:forged:permissions",
            cause_journal_id=journal["journal_id"], input=original["input"], resolution=original["resolution"])
        with self.assertRaisesRegex(ValueError, "fixed permission"):
            computation_measurement_ids(self.store, forged["computation_id"])

    def test_permission_admission_and_parent_link_survive_controller_loss(self):
        call = self.call()
        message = self.query(call)
        save = services._save

        def interrupt_before_link(db, journal, receipt):
            if receipt["permissions_computation_id"] is not None:
                raise RuntimeError("controller stopped while saving the permission link")
            return save(db, journal, receipt)

        with (patch.object(services, "_save", side_effect=interrupt_before_link),
              self.assertRaisesRegex(RuntimeError, "stopped while saving")):
            self.advance(message)
        parent = self.journals()[0]
        self.assertIsNone(parent["progress"]["candidate_service"]["permissions_computation_id"])
        with database(self.store) as db:
            self.assertIsNone(db.execute("SELECT computation_id FROM evaluation_computations WHERE cause_journal_id=?",
                                         (parent["journal_id"],)).fetchone())
        self.assertFalse(self.backend.effects)

        # Interrupt after both records commit, before the owning service starts
        # the computation. Procedure cleanup can now reconcile it independently.
        with (patch.object(services, "run_computation", side_effect=RuntimeError("controller stopped before submit")),
              self.assertRaisesRegex(RuntimeError, "stopped before submit")):
            self.advance(message)
        linked = lookup_request(self.store, parent["journal_id"])["progress"]["candidate_service"]["permissions_computation_id"]
        self.assertIsNotNone(linked)
        completed = run_computation(self.store, linked, backend=self.backend)
        self.assertTrue(completed["output"])
        self.assertIsNotNone(self.advance(message)["adapter_journal_id"])
        self.assertEqual(len(self.backend.effects), 1)

    def test_permission_backend_temporarily_not_ready_stays_pending(self):
        call = self.call()
        self.backend.ready = False
        message = self.query(call)
        result = self.advance(message)
        self.assertIsNone(result["terminal"])
        self.assertIsNone(result["adapter_journal_id"])
        self.assertFalse(self.backend.effects)
        self.backend.ready = True
        self.assertIsNotNone(self.advance(message)["adapter_journal_id"])

    def test_unknown_call_and_shared_service_never_run_permission_or_native_effect(self):
        unknown = self.advance(self.message({"type": "query_call", "query_id": "q", "call_id": "unknown"}))
        self.assertEqual(unknown["delivery"]["envelope"]["payload"]["code"], "forbidden")
        unsupported = self.advance(self.message({"type": "service_call", "service_id": "share",
            "service": "read_artifact", "arguments": {"ref": {"class": "File", "ref": "private"}}}))
        self.assertEqual(unsupported["terminal"]["outcome"], "unsupported")
        self.assertEqual(unsupported["delivery"]["envelope"]["payload"]["type"], "interface_error")
        with self.assertRaises(IdentityConflict):
            self.advance(self.message({"type": "service_call", "service_id": "share", "service": "use_tool", "arguments": {}}))
        self.assertEqual(len(self.backend.effects), 0)

    def test_wrong_coordinator_cannot_acquire_native_intent(self):
        call = self.call()
        message = self.query(call)
        wrong = services.CandidateServiceGateway(self.store, self.run, self.backend, coordinator_id="another")
        result = wrong.advance(self.actor, message)
        self.assertEqual(result["terminal"]["outcome"], "rejected")
        self.assertIsNone(result["adapter_journal_id"])
        self.assertFalse(self.backend.effects)

    def test_other_program_actor_cannot_query_or_cancel_original_call(self):
        call = self.call()
        fixture = self.f.f.f
        other = admit_candidate(self.store, self.run, "participant", fixture.candidate, fixture.task,
                                resolutions={"program": {}})["bindings"]["program"]
        append_program_message(self.store, other, "other-start", {"type": "program_started",
            "program_run_id": other, "role": "candidate", "options": None})
        for kind, identity in (("query_call", "query_id"), ("cancel_call", "cancel_id")):
            message = self.message({"type": kind, identity: "same", "call_id": call["call_id"]}, actor=other)
            result = self.gateway.advance(other, message)
            self.assertEqual(result["terminal"]["outcome"], "rejected")
            self.assertEqual(result["delivery"]["envelope"]["payload"]["code"], "forbidden")
            self.assertIsNone(result["adapter_journal_id"])
        self.assertFalse(self.backend.effects)

    def test_equal_query_and_cancel_business_ids_remain_distinct_service_namespaces(self):
        call = self.call(physical=False)
        queried = self.advance(self.query(call, "same"))
        cancelled = self.advance(self.cancel(call, "same"))
        self.assertNotEqual(queried["journal_id"], cancelled["journal_id"])
        self.assertEqual(queried["delivery"]["envelope"]["payload"]["type"], "call_query")
        self.assertEqual(cancelled["delivery"]["envelope"]["payload"]["type"], "cancel_received")
        self.assertFalse(cancelled["delivery"]["envelope"]["payload"]["accepted"])

    def test_terminal_reply_and_program_message_commit_atomically(self):
        call = self.call(physical=False)
        message = self.query(call)
        before = read_program_messages(self.store, self.actor, direction="outbound")
        with patch.object(services, "_reconcile_request", side_effect=RuntimeError("crash before terminal commit")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.advance(message)
        self.assertEqual(read_program_messages(self.store, self.actor, direction="outbound"), before)
        complete = self.advance(message)
        self.assertEqual(complete["terminal"]["outcome"], "ok")
        self.assertEqual(len(self.backend.effects), 1)

    def test_concurrent_duplicate_permission_intent_and_protected_progress(self):
        call = self.call()
        message = self.query(call)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(lambda _: self.advance(message), range(2)))
        self.assertEqual(values[0]["adapter_journal_id"], values[1]["adapter_journal_id"])
        self.assertEqual(len(self.backend.effects), 1)
        journal = lookup_request(self.store, values[0]["journal_id"])
        saved = save_request_progress(self.store, journal["journal_id"], {})
        self.assertEqual(saved["progress"]["candidate_service"], journal["progress"]["candidate_service"])
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal["journal_id"], {"candidate_service": {}})

    def test_changed_backend_or_gateway_contract_refuses_pending_dispatch(self):
        call = self.call()
        message = self.query(call)
        self.backend.config["changed"] = True
        with self.assertRaisesRegex(ValueError, "frozen admission"):
            self.advance(message)
        self.assertFalse(self.backend.effects)

    def test_preoccupied_native_identity_commits_conflict_without_adoption(self):
        call = self.call()
        message = self.query(call)
        parent, _ = self.gateway._admit(self.actor, message)
        accept_request(self.store, channel="adapter", scope_id="", request_id="candidate-service:" + parent["journal_id"] + ":adapter",
            method="inspect_call", params={"connection_id": "interactive-connection", "call_id": "wrong"},
            environment_version=self.f.f.f.fixture.environment, connection_id="interactive-connection", evaluation_run_id=self.run)
        with self.assertRaises(IdentityConflict) as error:
            self.advance(message)
        self.assertIsNotNone(error.exception.issue_id)
        self.assertIsNone(self.gateway.read(parent["journal_id"])["adapter_journal_id"])

    def test_resume_freezes_range_and_requires_confirmed_exact_delivery_ack(self):
        message = self.message({"type": "resume", "after_sequence": 0})
        pending = self.advance(message)
        self.assertEqual(self.proof_input(pending), {"principal": {"role": "candidate", "run_id": self.actor,
            "participant": "participant", "binding": "program"}, "service": "resume", "arguments": {"after_sequence": 0}})
        journal = pending["journal_id"]
        self.assertEqual(pending["resume"]["upper_sequence"], 2)
        append_program_message(self.store, self.actor, "later", {"type": "interface_error", "related_message_id": message, "code": "unsupported"})
        page = self.gateway.replay_page(journal)
        self.assertEqual([item["sequence"] for item in page], [1, 2])
        first = page[0]
        for phase in ("unconfirmed", "queued", "sending"):
            result = self.gateway.ack_replay(journal, 1, delivery_receipt={"replay_id": first["replay_id"], "message_id": first["message_id"], "sequence": 1, "phase": phase})
            self.assertEqual(result["resume"]["cursor"], 0)
        with self.assertRaises(ValueError):
            self.gateway.ack_replay(journal, 1)
        with self.assertRaises(ValueError):
            self.gateway.ack_replay(journal, 1, delivery_receipt={"replay_id": first["replay_id"], "message_id": "other", "sequence": 1, "phase": "sent"})
        with self.assertRaises(ValueError):
            self.gateway.ack_replay(journal, 2, delivery_receipt={"replay_id": page[1]["replay_id"], "message_id": page[1]["message_id"], "sequence": 2, "phase": "sent"})
        with self.assertRaises(ValueError):
            self.gateway.ack_replay(journal, 1, delivery_receipt={"message_id": first["message_id"], "sequence": 1, "phase": "sent"})
        self.gateway.ack_replay(journal, 1, delivery_receipt={"replay_id": first["replay_id"], "message_id": first["message_id"], "sequence": 1, "phase": "sent"})
        restarted = services.CandidateServiceGateway(self.store, self.run, None, coordinator_id="coordinator")
        self.assertEqual(restarted.advance(self.actor, message)["resume"]["cursor"], 1)
        final = restarted.ack_replay(journal, 2, delivery_receipt={"replay_id": page[1]["replay_id"], "message_id": page[1]["message_id"], "sequence": 2, "phase": "sent"})
        self.assertEqual(final["terminal"], {"outcome": "ok", "value": None})
        self.assertEqual(restarted.replay_page(journal), [])
        self.assertEqual(restarted.advance(self.actor, message), final)
        self.assertEqual(len(self.backend.effects), 1)

    def test_resume_large_json_cursor_is_empty_after_permission_not_sql_overflow(self):
        message = self.message({"type": "resume", "after_sequence": 2 ** 100})
        result = self.advance(message)
        self.assertEqual(result["terminal"]["outcome"], "ok")
        self.assertEqual(self.gateway.replay_page(result["journal_id"]), [])
        self.assertEqual(self.proof_input(result)["arguments"]["after_sequence"], 2 ** 100)
        self.assertEqual(len(self.backend.effects), 1)

    def test_resume_rechecks_revoked_observation_and_actor_close_before_ack(self):
        handle = self.f.handle()
        append_program_message(self.store, self.actor, "observation", {"type": "observation", "measurement_id": self.f.measurement["measurement_id"],
            "decision": "choose", "observation_id": "o", "phase": "initial", "available": True, "data": None,
            "reply_handle": handle, "operation": "work"})
        message = self.message({"type": "resume", "after_sequence": 2})
        pending = self.advance(message)
        page = self.gateway.replay_page(pending["journal_id"])
        self.assertIsNotNone(page[0]["envelope"])
        closed = self.f.f.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=time.time())
        ingest_system_request(self.store, closed, coordinator_id="coordinator")
        self.assertIsNone(self.gateway.replay_page(pending["journal_id"])[0]["envelope"])
        result = self.gateway.ack_replay(pending["journal_id"], 3)
        self.assertEqual(result["resume"]["receipts"][0]["phase"], "filtered")
        another = self.advance(self.message({"type": "resume", "after_sequence": 0}))
        self.close_actor()
        self.assertTrue(all(item["envelope"] is None for item in self.gateway.replay_page(another["journal_id"])))


if __name__ == "__main__":
    unittest.main()
