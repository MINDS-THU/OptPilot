"""Exercise the Generator manager with real Core journals and a provider double."""

from copy import deepcopy
import os
import time
import unittest
from unittest.mock import patch

import test_evaluation_ledger as fixture
from test_function_runtime import BackendDouble, raw_output
from optpilot._evaluation_requests import accept_request, lookup_request, save_request_progress
from optpilot._evaluation_trials import trial_service_resolution
from optpilot._evaluation_wall_time import read_wall_time_program_ends
from optpilot._experiment_store import database, encode, transaction
from optpilot._generator_execution import GeneratorExecutionManager, GeneratorStartRejected, GeneratorStartUnavailable
from optpilot._generator_services import GeneratorTrialGateway
from optpilot.candidate_runtime import CandidateDockerBackend, GuardianRequestUnconfirmed
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation, read_actor
from optpilot.procedure_services import ProcedureService, ProcedureServiceGateway, procedure_service_resolution
from optpilot.sdk.protocol import error_result


class GeneratorProviderDouble(CandidateDockerBackend):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.submitted = {}
        self.frames = {}
        self.replies = {}
        self.send_attempts = []
        self.cancelled = []
        self.ended = set()
        self.lose_delivery = False
        self.delivery_phase = "sent"

    def _connect(self):
        return None

    def submit(self, submission, request):
        if submission in self.submitted and self.submitted[submission] != request:
            raise AssertionError("Native submission changed during recovery")
        self.submitted[submission] = deepcopy(request)
        return self.inspect(submission, "native:" + submission)

    def inspect(self, submission, backend_execution_id):
        if backend_execution_id != "native:" + submission:
            raise AssertionError("Inspect must identify the original native execution")
        return {"status": "succeeded" if submission in self.ended else "running", "uncertainty": False,
                "native": None, "backend_execution_id": backend_execution_id}

    def cancel_submission(self, submission, request):
        if submission in self.submitted and self.submitted[submission] != request:
            raise AssertionError("Cancellation must use the original request")
        self.cancelled.append(submission)
        return {"status": "cancelled", "uncertainty": False, "native": None}

    def submission_result(self, submission):
        return {"status": "unavailable", "issues": [], "usage": []}

    def add(self, submission, request):
        frames = self.frames.setdefault(submission, [])
        sequence = len(frames) + 1
        frames.append({"message_id": f"generator-request:{sequence}", "sequence": sequence, "payload": request})

    def poll_output(self, submission, *, after_sequence, limit):
        return self.frames.get(submission, [])[after_sequence:after_sequence + limit]

    def deliver_input(self, submission, frame):
        self.send_attempts.append(deepcopy(frame))
        key = (submission, frame["message_id"])
        original = self.replies.setdefault(key, deepcopy(frame))
        if original != frame:
            raise AssertionError("Delivery retry changed the exact saved envelope")
        if self.lose_delivery:
            self.lose_delivery = False
            raise OSError("Guardian admits reply, but delivery receipt is lost")
        return {"message_id": frame["message_id"], "sequence": frame["sequence"], "phase": self.delivery_phase}


class _GeneratorExecutionFixture:
    def setUp(self):
        fixture.EvaluationLedgerTest.setUp(self)
        self.run = "generator-evaluation"
        candidate, task = fixture.EvaluationLedgerTest.candidate_fixture(self)
        self.trial_candidate = candidate
        instance = self.save("TaskInstance", {"task": task, "parameters": None,
            "background": {"prepare": [], "programs": {}, "checks": []}}, "train")
        self.instances = [instance]
        self.options = {"fixed": "program options"}
        program = {**self.generator_program(), "options_schema": {"type": "object"}}
        self.definition = self.save("CandidateGenerator", {"program": program, "options": self.options}, "generator")
        self.document["spec"].update({"participants": {"search": self.definition, "direct": candidate},
            "instances": self.instances, "trials": {"search": {"instances": self.instances,
                "feedback": self.function, "feedback_schema": True}}})
        self.version = register_definition(self.store, self.document, artifact_id="experiment")["ref"]
        self.provider = self.make_provider()
        runtime = fixture.document("RuntimeSettings", {"backends": {"cpu": self.provider.binding(self.store)},
                    "participants": {"search": {"generator": "cpu"}}})
        self.permission_backend = BackendDouble(self)
        self.permission_backend.output = raw_output("true")
        services = {"start_generator": ProcedureService({"type": "object"}, {"type": "string"}, self.start)}
        resolution = procedure_service_resolution(self.store, services, evaluation_version=self.version,
                                                  permission_backend=self.permission_backend)
        trial_resolution = trial_service_resolution(self.store, evaluation_version=self.version,
                                                     permission_backend=self.permission_backend)
        allocate_evaluation(self.store, self.version, runtime, run_id=self.run)
        admitted = admit_evaluation(self.store, self.run, resolution={
            "procedure_services": resolution, "generator_trial_service": trial_resolution, "interaction": {
                "generator_providers": {"cpu": {"binding": self.provider.binding(self.store), "description": self.provider.describe()}},
            },
        })
        self.procedure_id = admitted["procedure_run_id"]
        self.gateway = ProcedureServiceGateway(self.store, self.run, services, self.permission_backend)
        self.attempts = []
        self.manager = self.make_manager()

    def save(self, kind, spec, artifact):
        return register_definition(self.store, fixture.document(kind, spec), artifact_id=artifact)["ref"]

    def generator_program(self):
        return self.function

    def make_provider(self):
        return GeneratorProviderDouble(self.root / "provider", resource_store=self.store, image_id="sha256:" + "1" * 64)

    def make_manager(self):
        return GeneratorExecutionManager(self.store, self.run, backend={"cpu": self.provider}, handler=self.handle)

    def start(self, store, journal_id, params):
        try:
            return {"outcome": "ok", "value": self.manager.start_generator(journal_id, params)}
        except GeneratorStartRejected as error:
            return error_result("rejected", "generator_rejected", str(error))
        except GeneratorStartUnavailable as error:
            return error_result("unsupported", "generator_unavailable", str(error))

    def request_start(self, request_id="start", participant="search"):
        return self.gateway.dispatch(self.procedure_id, {"id": request_id, "method": "start_generator",
                                                       "params": {"participant": participant}})

    def handle(self, actor, request):
        self.attempts.append((actor, deepcopy(request)))
        return {"outcome": "ok", "value": len(self.attempts)}


@unittest.skipUnless(os.name == "posix", "Generator manager requires POSIX flock")
class GeneratorExecutionTests(_GeneratorExecutionFixture, unittest.TestCase):
    def test_start_uses_original_gateway_grant_and_recovers_same_execution(self):
        other = accept_request(self.store, channel="service", scope_id=self.procedure_id, actor_run_id=self.procedure_id,
                               request_id="unauthorized", method="start_generator", params={"participant": "search"})
        with self.assertRaisesRegex(ValueError, "authorized procedure"):
            self.manager.start_generator(other["journal_id"], other["params"])
        with self.assertRaisesRegex(ValueError, "reserved"):
            save_request_progress(self.store, other["journal_id"], {"generator_execution": {}})
        self.assertEqual(self.request_start("direct", "direct")["outcome"], "rejected")
        self.assertEqual(self.request_start("missing", "missing")["outcome"], "rejected")

        reply = self.request_start()
        self.assertEqual(reply["outcome"], "ok", reply)
        actor = reply["value"]
        initial = self.manager.get_program(actor)
        self.assertEqual(initial["status"], "submitted")
        self.assertEqual(self.provider.submitted, {})
        self.manager = self.make_manager()
        self.manager.tick()
        self.assertEqual(self.request_start(), reply)
        self.assertEqual(self.manager.get_program(actor)["execution_ids"], initial["execution_ids"])
        self.assertEqual(self.manager.get_program(actor)["status"], "running")
        self.assertIsNone(self.manager.get_program(actor)["candidates"])
        self.assertEqual(len(self.provider.submitted), 1)
        native = next(iter(self.provider.submitted.values()))["input"]
        self.assertEqual(native["start"]["payload"], {"type": "program_started", "role": "generator",
                         "program_run_id": actor, "options": self.options, "instances": self.instances})
        self.assertEqual(native["resources"], [])
        self.assertEqual(read_actor(self.store, actor)["definition_version"], self.definition)

    def test_lost_reply_receipt_replays_exact_frame_without_dispatching_again(self):
        actor = self.request_start()["value"]
        submission = "generator-program:" + actor
        request = {"id": "stable", "method": "get_trial", "params": {"submission_id": "trial"}}
        self.provider.add(submission, request)
        self.provider.add(submission, request)
        self.provider.lose_delivery = True
        self.manager.tick()
        self.assertEqual(self.attempts, [(actor, request)])
        self.assertTrue(self.manager.get_program(actor)["uncertainty"])

        self.manager = self.make_manager()
        self.manager.tick()
        self.assertEqual(self.attempts, [(actor, request), (actor, request)])
        first, retry, second = self.provider.send_attempts
        self.assertEqual(first, retry)
        self.assertEqual(first["payload"], {"id": "stable", "outcome": "ok", "value": 1})
        self.assertEqual(second["payload"], {"id": "stable", "outcome": "ok", "value": 2})
        self.assertEqual([first["sequence"], second["sequence"]], [2, 3])
        self.assertFalse(self.manager.get_program(actor)["uncertainty"])

    def test_feedback_artifact_access_requires_the_original_sent_reply(self):
        actor = self.request_start()["value"]
        other = self.request_start("another-run-of-same-generator")["value"]
        self.manager.tick()
        submission = "generator-program:" + actor
        artifact = self.root / "feedback.txt"
        artifact.write_text("filtered feedback", encoding="utf8")
        file_ref = freeze_file(self.store, artifact)
        directory = self.root / "feedback"
        directory.mkdir()
        (directory / "result.txt").write_text("filtered directory", encoding="utf8")
        directory_ref = freeze_directory(self.store, directory)
        untagged = freeze_file(self.store, directory / "result.txt")
        with patch.object(self.provider, "read_generator_artifact", return_value={"path": "/work/granted"}) as stage:
            gateway = GeneratorTrialGateway(self.store, self.run, permission_backend=self.permission_backend,
                                            artifact_stage=self.manager.read_artifact)
            self.manager.handler = gateway.dispatch

            def read(identity, ref, *, owner=actor):
                return gateway.dispatch(owner, {"id": identity, "method": "read_artifact", "params": {"ref": ref}})

            request = {"submission_id": "trial", "candidate": self.trial_candidate, "instance": self.instances[0]}
            initial = gateway.dispatch(actor, {"id": "submit", "method": "submit_trial", "params": {"request": request}})
            self.assertEqual(initial["outcome"], "ok", initial)
            # Seed the completion ledger's public projection. This test drives
            # the authentic service snapshot and delivery, not the feedback calculation.
            outcome = {**initial["value"], "status": "succeeded",
                       "feedback": {"references": [file_ref, directory_ref], "hash_only": untagged["ref"]}}
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id=?",
                           (encode(outcome), request["submission_id"]))
            feedback = {"id": "get-feedback", "method": "poll_trials", "params": {"submission_ids": ["trial"]}}
            self.assertEqual(gateway.dispatch(actor, feedback), {"outcome": "ok", "value": [outcome]})
            for identity, owner in (("unread", actor), ("actor-isolated", other)):
                self.assertEqual(read(identity, file_ref, owner=owner)["error"]["code"], "artifact_unavailable")
            with database(self.store) as db:
                feedback_journal = db.execute("SELECT journal_id FROM evaluation_requests WHERE scope_id=? AND request_id=?",
                                              (actor, feedback["id"])).fetchone()[0]
            with self.assertRaisesRegex(ValueError, "reserved"):
                save_request_progress(self.store, feedback_journal, {"generator_execution": {"feedback_delivery": {}}})

            self.provider.add(submission, feedback)
            self.provider.delivery_phase = "queued"
            self.manager.tick()
            self.assertEqual(read("queued", file_ref)["error"]["code"], "artifact_unavailable")
            self.assertNotIn("generator_execution", lookup_request(self.store, feedback_journal)["progress"])
            self.provider.delivery_phase = "sent"
            self.provider.lose_delivery = True
            self.manager.tick()
            self.assertEqual(read("lost-receipt", file_ref)["error"]["code"], "artifact_unavailable")
            stage.assert_not_called()

            self.manager = self.make_manager()
            self.manager.handler = gateway.dispatch
            self.manager.tick()
            marker = lookup_request(self.store, feedback_journal)["progress"]["generator_execution"]["feedback_delivery"]
            self.assertEqual(marker["receipt"]["phase"], "sent")
            self.assertTrue(all(frame == self.provider.send_attempts[0] for frame in self.provider.send_attempts))
            for identity, ref in (("file", file_ref), ("directory", directory_ref)):
                self.assertEqual(read(identity, ref), {"outcome": "ok", "value": {"path": "/work/granted"}})
            self.assertEqual(read("still-isolated", file_ref, owner=other)["error"]["code"], "artifact_unavailable")
            self.assertEqual(read("hash-only", untagged)["error"]["code"], "artifact_unavailable")
            self.assertEqual(stage.call_count, 2)
            self.assertTrue(all(call.args == (submission,) for call in stage.call_args_list))

    def test_stop_before_native_submit_creates_only_original_tombstone(self):
        actor = self.request_start()["value"]
        original = self.manager.get_program(actor)["execution_ids"]
        self.assertEqual(self.manager.stop()[0]["status"], "cancelled")
        self.assertEqual(self.manager.tick()[0]["execution_ids"], original)
        self.assertFalse(self.provider.submitted)
        self.assertEqual(self.provider.cancelled, ["generator-program:" + actor])

    def test_recovery_advances_created_but_not_started_native_execution(self):
        actor = self.request_start()["value"]
        submission = "generator-program:" + actor
        start = self.provider.submit
        before_start = {"status": "accepted", "uncertainty": False, "native": {"phase": "created"},
                        "backend_execution_id": "native:" + submission}
        with patch.object(self.provider, "submit", side_effect=[before_start]) as submit:
            self.assertEqual(self.manager.tick()[0]["status"], "accepted")
            created = submit.call_args
        self.manager = self.make_manager()
        with patch.object(self.provider, "submit", wraps=start) as submit:
            self.assertEqual(self.manager.tick()[0]["status"], "running")
            self.assertEqual(submit.call_args, created)

    def test_guardian_reply_race_can_confirm_original_program_exit(self):
        actor = self.request_start()["value"]
        submission = "generator-program:" + actor
        request = {"id": "stable", "method": "get_trial", "params": {"submission_id": "trial"}}
        self.provider.add(submission, request)
        with patch.object(self.provider, "deliver_input", side_effect=GuardianRequestUnconfirmed) as send:
            self.assertTrue(self.manager.tick()[0]["uncertainty"])
            send.assert_called_once()
        self.provider.ended.add(submission)
        self.assertEqual(self.manager.tick()[0]["status"], "succeeded")
        self.assertEqual(self.manager.tick()[0]["status"], "succeeded")
        self.assertEqual(self.attempts, [(actor, request)])

    def test_failed_readiness_allocates_no_actor_and_no_native_effect(self):
        with patch.object(self.provider, "prepare", return_value={"ready": False, "issues": ["missing image"],
                                                                 "versions": [], "estimates": {}}):
            reply = self.request_start()
        self.assertEqual(reply["outcome"], "unsupported", reply)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_actors WHERE role='generator'").fetchone()[0], 0)
            journal_id = db.execute("SELECT journal_id FROM evaluation_requests WHERE method='start_generator'").fetchone()[0]
        self.assertTrue(lookup_request(self.store, journal_id)["progress"]["execution_preparations"])
        self.assertFalse(self.provider.submitted)

    def test_changed_provider_description_is_rejected_before_preparation(self):
        description = {**self.provider.describe(), "meters": {}}
        with patch.object(self.provider, "describe", return_value=description), patch.object(self.provider, "prepare") as prepare:
            reply = self.request_start()
        self.assertEqual(reply["outcome"], "rejected", reply)
        prepare.assert_not_called()


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "opt-in actual Docker feedback transport")
class GeneratorFeedbackDockerTest(_GeneratorExecutionFixture, unittest.TestCase):
    def generator_program(self):
        source = self.root / "feedback-generator"
        source.mkdir()
        (source / "main.py").write_text('''
import json
from pathlib import Path
import sys

def read():
    return json.loads(sys.stdin.readline())

def call(identity, method, params):
    while True:
        print(json.dumps({"id": identity, "method": method, "params": params}), flush=True)
        reply = read()
        assert reply["id"] == identity, reply
        if reply["outcome"] != "unconfirmed":
            assert reply["outcome"] == "ok", reply
            return reply["value"]

assert read()["role"] == "generator"
trial = call("get-feedback", "get_trial", {"submission_id": "native-trial"})
path = call("read-feedback", "read_artifact", {"ref": trial["feedback"]["file"]})["path"]
assert Path(path).read_bytes() == b"feedback-only content"
''', encoding="utf8")
        return {"source": freeze_directory(self.store, source), "command": ["python3", "main.py"]}

    def make_provider(self):
        from test_docker_execution_backend_real import IMAGE

        return CandidateDockerBackend(self.root / "provider", resource_store=self.store,
                                      image_id=os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE), timeout_seconds=180)

    def _remove_native(self, submission):
        job = self.provider.journal.read(submission)
        if job is not None:
            container = self.provider._inspect_container(job)
            if container is not None:
                result = self.provider._command(["container", "rm", "--force", container["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_confirmed_feedback_delivery_maps_actual_bytes_inside_the_generator(self):
        actor = self.request_start()["value"]
        submission = "generator-program:" + actor
        self.addCleanup(self._remove_native, submission)
        artifact = self.root / "sealed-feedback.txt"
        artifact.write_bytes(b"feedback-only content")
        ref = freeze_file(self.store, artifact)
        gateway = GeneratorTrialGateway(self.store, self.run, permission_backend=self.permission_backend,
                                        artifact_stage=self.manager.read_artifact)
        self.manager.handler = gateway.dispatch
        trial = {"submission_id": "native-trial", "candidate": self.trial_candidate, "instance": self.instances[0]}
        submitted = gateway.dispatch(actor, {"id": "submit", "method": "submit_trial", "params": {"request": trial}})
        self.assertEqual(submitted["outcome"], "ok", submitted)
        outcome = {**submitted["value"], "status": "succeeded", "feedback": {"file": ref}}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id=?",
                       (encode(outcome), trial["submission_id"]))
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            state = self.manager.tick()[0]
            if state["status"] in ("succeeded", "failed") and not state["uncertainty"]:
                self.assertEqual(state["status"], "succeeded", self.provider.submission_result(submission))
                break
            time.sleep(.15)
        else:
            self.fail("Native Generator never confirmed its feedback artifact read.")
        with database(self.store) as db:
            evidence = db.execute("""SELECT request_id, json_extract(terminal_json,'$.outcome'),
                json_extract(progress_json,'$.generator_execution.feedback_delivery.receipt.phase')
                FROM evaluation_requests WHERE actor_run_id=? AND request_id IN ('get-feedback','read-feedback')
                ORDER BY rowid""", (actor,)).fetchall()
        self.assertEqual([tuple(row) for row in evidence], [("get-feedback", "ok", "sent"), ("read-feedback", "ok", None)])
        ends = read_wall_time_program_ends(self.store, self.run, participant="search")
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["evidence"]["program_run_id"], actor)
        self.assertEqual(ends[0]["evidence"]["exit_code"], 0)
        self.assertLessEqual(ends[0]["actual_ended_at"], ends[0]["confirmed_at"])
        self.manager.tick()
        self.assertEqual(read_wall_time_program_ends(self.store, self.run), ends)
