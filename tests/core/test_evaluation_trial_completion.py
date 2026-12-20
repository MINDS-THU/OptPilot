"""Trial completion reuses only authorized, frozen evaluation evidence."""

from copy import deepcopy
import os
import unittest

from optpilot._content_identity import request_digest
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_results import admit_score, finish_score
from optpilot._evaluation_store import put_json, read_json
from optpilot._evaluation_trial_completion import TrialProcedureServices, poll_trial_requests, settle_abandoned_trials
from optpilot._evaluation_trials import read_trial, trial_service_resolution
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_store import read_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation, record_actor_state
from optpilot.procedure_services import ProcedureServiceGateway, procedure_service_resolution

import test_evaluation_trial_submissions as fixture
from test_evaluation_ledger import document
from test_evaluation_records import boundary
from test_function_runtime import BackendDouble, raw_output


class FeedbackBackend(BackendDouble):
    def __init__(self, context):
        super().__init__(context)
        self.result_output = raw_output('{"value":2}')
        self.pending_feedback = False

    def results(self, identity):
        submission = identity.removeprefix("native:")
        value = super().results(identity)
        data = self.requests[submission]["input"]["stdin"]
        if "service" not in data:
            if self.pending_feedback:
                return {"status": "pending", "issues": [], "usage": []}
            value["value"] = self.result_output
        return value


@unittest.skipUnless(os.name == "posix", "Permission runtime requires POSIX flock")
class EvaluationTrialCompletionTest(unittest.TestCase):
    save = fixture.EvaluationTrialSubmissionTest.save
    frame = fixture.EvaluationTrialSubmissionTest.frame
    prepare = fixture.EvaluationTrialSubmissionTest.prepare
    submit = fixture.EvaluationTrialSubmissionTest.submit

    def setUp(self):
        fixture.EvaluationTrialSubmissionTest.setUp(self)
        self.initial = self.submit(self.frame())["value"]
        self.add_measurement("m")
        self.score = self.make_score("first-score", ["m"])
        self.completion = {"status": "succeeded", "measurement_ids": ["m"], "scores": [self.score]}

    def launch(self, run_id):
        self.backend = FeedbackBackend(self)
        self.backend.output = raw_output("true")
        self.task = self.instance_doc["spec"]["task"]
        interface = read_definition(self.store, self.task)["document"]["spec"]["environment_interface"]
        self.environment = self.save(document("Environment", {
            "environment_interface": interface, "mode": "connect", "config": None, "backends": {},
            "implementation": {**self.function, "options_schema": {"type": "null"}},
        }), "lab")
        evaluation = deepcopy(self.evaluation_doc)
        evaluation["spec"]["environments"] = {"lab": self.environment}
        evaluation["spec"]["trials"]["search"]["feedback_schema"] = {"type": "object", "required": ["value"]}
        version = self.save(evaluation, "trial-completion-evaluation")
        self.procedure = run_id + "-procedure"
        self.actor = run_id + "-search"
        self.services = TrialProcedureServices(self.backend).definitions()
        gateway = procedure_service_resolution(self.store, self.services, evaluation_version=version, permission_backend=self.backend)
        resolution = trial_service_resolution(self.store, evaluation_version=version, permission_backend=self.backend)
        allocate_evaluation(self.store, version, self.runtime, run_id=run_id, at=1)
        admit_evaluation(self.store, run_id, resolution={"generator_trial_service": resolution, "procedure_services": gateway},
                         procedure_run_id=self.procedure, at=2)
        self.gateway = ProcedureServiceGateway(self.store, run_id, self.services, self.backend)
        opening = accept_request(self.store, channel="adapter", scope_id="", request_id="open", method="open", params={},
                                 environment_version=self.environment, evaluation_run_id=run_id)
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_actors
                   (run_id,evaluation_run_id,role,managed,participant,definition_version,definition_pointer,
                    options_json,resolution_json,admitted_at)
                   VALUES (?,?,'generator',0,'search',?,'/spec/program',?,'{}',3)""",
                       (self.actor, run_id, self.generator, encode(self.options)))
            db.execute("""INSERT INTO evaluation_systems(system_id,coordinator_id,clock_mode,last_position,boundary_json,first_seen_at)
                          VALUES ('system','coordinator','external',2,?,3)""", (encode(boundary(2, 8)),))
            db.execute("""INSERT INTO evaluation_connections
                        (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,initial_blob,events_json,
                         adapter_description_json,resolution_json,session_json,opened_at)
                         VALUES ('connection',?,?,'system',?,?,'[]','{}','{}','{}',3)""",
                       (run_id, self.environment, opening["journal_id"], put_json(db, None)))
            db.execute("""INSERT INTO evaluation_candidate_runs
                       (id,evaluation_run_id,participant,candidate_version,task_version,created_at)
                       VALUES ('candidate',?,'search',?,?,3)""", (run_id, self.candidate, self.task))
            db.execute("""INSERT INTO evaluation_message_streams
                        (sender_id,system_id,environment_version,registration_connection_id,registered_at) VALUES ('sender','system',?,'connection',3)""", (self.environment,))
            for i in (1, 2):
                payload = {"type": "event", "event": "tick", "data": i}
                envelope = {"message_id": f"message-{i}", "sender_id": "sender", "system_id": "system",
                            "sequence": i, "system_time": None, "payload": payload}
                db.execute("""INSERT INTO evaluation_message_records (record_id,message_id,system_id,sender_id,sequence,
                            position,wall_time,payload_type,envelope_blob) VALUES (?,?,'system','sender',?,?,4,'event',?)""",
                           (str(i), envelope["message_id"], i, i, put_json(db, envelope)))

    def add_measurement(self, identity, *, submission_id="s"):
        with database(self.store) as db, transaction(db):
            request = {"submission_id": "submission-" + identity, "participant": "search", "purpose": "trial",
                       "trial_submission_id": submission_id, "instance": self.instance, "candidate_run_id": "candidate",
                       "connection_id": "connection"}
            content = {"request": request, "evaluation_run_id": "evaluation", "actor_run_id": self.procedure}
            db.execute("""INSERT INTO evaluation_measurements
                (measurement_id,submission_id,submission_blob,submission_digest,evaluation_run_id,participant,purpose,
                 trial_submission_id,task_instance_version,candidate_version,candidate_run_id,connection_id,status,
                 start_json,end_json,record_ids_json,created_at,updated_at)
                VALUES (?,?,?,?, 'evaluation','search','trial',?,?,?,'candidate','connection','completed',?,?,'["1"]',3,8)""",
                (identity, request["submission_id"], put_json(db, content), request_digest(content), submission_id,
                 self.instance, self.candidate, encode(boundary(0, 4)), encode(boundary(1, 7))))

    def make_score(self, identity, measurements):
        journal = accept_request(self.store, channel="service", scope_id=self.procedure, actor_run_id=self.procedure,
                                 request_id=identity, method="score", params={"measurement_ids": measurements})
        saved = admit_score(self.store, journal["journal_id"],
                            resolve_sources=lambda *_: {"sources": {}, "evidence": {"record_ids": [], "gaps": [], "errors": {}}})
        computation = admit_computation(self.store, "evaluation", purpose="score", owner_version=self.task, function_pointer="/spec/score/compute",
                                        cause_key="score:" + identity, cause_journal_id=journal["journal_id"], input=saved["input"], resolution={})
        finish_computation(self.store, computation["computation_id"], output=2)
        result = {"score_id": saved["score_id"], "measurement_ids": measurements, "status": "complete", "value": 2}
        return finish_score(self.store, saved["score_id"], result, computation_id=computation["computation_id"])["result"]

    def dispatch(self, method, identity, params):
        return self.gateway.dispatch(self.procedure, {"id": identity, "method": method, "params": params})

    def complete(self, identity, completion=None):
        return self.dispatch("complete_trial", identity, {"submission_id": "s", "completion": completion or self.completion})

    def attempts(self):
        with database(self.store) as db:
            return [dict(row) for row in db.execute("""SELECT a.*, c.input_blob FROM evaluation_trial_feedback_attempts a
                JOIN evaluation_computations c USING(computation_id) ORDER BY a.rowid""")]

    def test_permission_and_poll_snapshots_follow_derived_progress_and_completion(self):
        forged = accept_request(self.store, channel="service", scope_id=self.procedure, request_id="forged",
                                method="poll_trial_requests", params={}, actor_run_id=self.procedure)["journal_id"]
        with self.assertRaisesRegex(ValueError, "authorized gateway dispatch"):
            poll_trial_requests(self.store, forged)
        poll = self.dispatch("poll_trial_requests", "poll-a", {})
        self.assertEqual(poll["value"], [{"request": self.frame()["params"]["request"], "cancel_requested": False,
                                         "principal": {"role": "generator", "run_id": self.actor, "participant": "search"}}])
        self.assertEqual(read_trial(self.store, self.actor, "s"), {**self.initial, "status": "running", "measurement_ids": ["m"]})
        paths = [item["path"] for item in evaluation_close_blockers(self.store, "evaluation")]
        self.assertIn("trials/s", paths)
        reply = self.complete("completed")
        self.assertEqual(reply["value"], {**self.initial, "status": "succeeded", "measurement_ids": ["m"], "feedback": {"value": 2}})
        self.assertEqual(self.dispatch("poll_trial_requests", "poll-a", {}), poll)
        self.assertEqual(self.dispatch("poll_trial_requests", "poll-b", {})["value"], [])
        self.assertEqual(read_trial(self.store, self.actor, "s"), reply["value"])

    def test_frozen_input_is_reused_after_failed_feedback_and_late_evidence(self):
        self.backend.result_output = raw_output("2")
        failed = self.complete("invalid-feedback")
        self.assertEqual(failed["value"]["status"], "succeeded")
        self.assertNotIn("feedback", failed["value"])
        self.assertEqual(failed["value"]["error"], "Trial feedback could not be produced.")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET record_ids_json='[\"1\",\"2\"]' WHERE measurement_id='m'")
        self.backend.result_output = raw_output('{"value":8}')
        changed = self.complete("changed-completion", {**self.completion, "error": "changed"})
        self.assertEqual(changed["error"]["code"], "identity_conflict")
        succeeded = self.complete("valid-feedback")
        self.assertEqual(succeeded["value"]["feedback"], {"value": 8})
        self.assertEqual(self.complete("invalid-feedback"), failed)
        self.assertEqual(self.complete("another-retry")["value"], succeeded["value"])
        attempts = self.attempts()
        self.assertEqual([item["feedback_succeeded"] for item in attempts], [0, 1])
        self.assertEqual(attempts[0]["input_blob"], attempts[1]["input_blob"])
        with database(self.store) as db:
            frozen = read_json(db, attempts[0]["input_blob"])
        self.assertEqual(frozen["scores"], [self.score])
        self.assertEqual([record["record_id"] for record in frozen["records"]], ["1"])
        self.assertEqual(frozen["measurements"][0]["record_ids"], ["1"])

    def test_unfinished_measurements_forged_scores_and_overlaps_reject_before_feedback(self):
        for identity, scores in [
            ("forged-score", [{**self.score, "value": 100}]),
            ("repeated-score", [self.score, self.score]),
            ("overlap", [self.score, self.make_score("second-score", ["m"])]),
            ("unscored", []),
        ]:
            with self.subTest(identity=identity):
                rejected = self.complete(identity, {**self.completion, "scores": scores})
                self.assertEqual(rejected["error"]["code"], "invalid_completion")
        self.add_measurement("foreign", submission_id="other-trial")
        wrong = self.complete("wrong", {**self.completion, "measurement_ids": ["foreign"]})
        self.assertEqual(wrong["error"]["code"], "invalid_completion")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='closing' WHERE measurement_id='m'")
        rejected = self.complete("unfinished")
        self.assertEqual(rejected["error"]["code"], "invalid_completion")
        self.assertEqual(self.attempts(), [])

    def test_pending_feedback_recovers_original_attempt_before_retry(self):
        self.backend.pending_feedback = True
        pending = self.complete("original")
        self.assertEqual(pending["outcome"], "unconfirmed")
        retry_pending = self.complete("new")
        self.assertEqual(retry_pending["outcome"], "unconfirmed")
        self.assertEqual(len(self.attempts()), 1)
        self.backend.pending_feedback = False
        retry = self.complete("new")
        original = self.complete("original")
        self.assertEqual(retry["value"], original["value"])
        self.assertEqual(len(self.attempts()), 1)


    def record_procedure_exit(self, status):
        execution = prepare_execution(
            self.store, submission_id="procedure-execution", backend_binding=self.backend.binding(self.store),
            backend_description=self.backend.describe(), input=None,
            prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "program_run", "id": self.procedure}, {"kind": "evaluation_run", "id": "evaluation"}],
        )
        update_execution(self.store, execution["execution_id"], state={
            "status": status, "uncertainty": False, "backend_execution_id": "process", "native": None,
        })
        record_actor_state(self.store, self.procedure, {
            "status": status, "uncertainty": False, "execution_ids": [execution["execution_id"]], "candidates": None,
        })

    def test_abandoned_trials_only_settle_after_confirmed_exit_and_measurement_cleanup(self):
        with self.assertRaisesRegex(ValueError, "confirmed procedure termination"):
            settle_abandoned_trials(self.store, "evaluation", "cancelled")
        self.record_procedure_exit("cancelled")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='closing' WHERE measurement_id='m'")
        self.assertEqual(settle_abandoned_trials(self.store, "evaluation", "cancelled"), [])
        self.assertIn("trials/s", {item["path"] for item in evaluation_close_blockers(self.store, "evaluation")})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='cancelled' WHERE measurement_id='m'")
        results = settle_abandoned_trials(self.store, "evaluation", "cancelled")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "cancelled")
        self.assertEqual(results[0]["measurement_ids"], ["m"])
        self.assertEqual(read_trial(self.store, self.actor, "s"), results[0])
        self.assertEqual(settle_abandoned_trials(self.store, "evaluation", "cancelled"), [])
        self.assertNotIn("trials/s", {item["path"] for item in evaluation_close_blockers(self.store, "evaluation")})

    def test_abandonment_leaves_admitted_feedback_attempt_recoverable(self):
        self.backend.pending_feedback = True
        self.assertEqual(self.complete("original")["outcome"], "unconfirmed")
        self.record_procedure_exit("succeeded")
        self.assertEqual(settle_abandoned_trials(self.store, "evaluation", "succeeded"), [])
        self.assertIn("trials/s", {item["path"] for item in evaluation_close_blockers(self.store, "evaluation")})
        self.backend.pending_feedback = False
        self.assertEqual(self.complete("original")["value"]["feedback"], {"value": 2})
        self.assertEqual(self.attempts()[0]["feedback_succeeded"], 1)
