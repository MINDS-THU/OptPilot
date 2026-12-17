"""Trial admission uses authenticated Generator evidence and one atomic count."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import sqlite3
from threading import Barrier
import unittest
from unittest.mock import patch

from optpilot._evaluation_computations import admit_computation
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_trials import (
    accept_trial_service_request,
    admit_trial_service_permission,
    admit_trial_submission,
    read_trial,
    read_trials,
    trial_service_resolution,
)
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_store import register_definition, read_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.function_runtime import run_computation
import test_evaluation_ledger as fixture
from test_evaluation_ledger import document
from test_function_runtime import BackendDouble, raw_output


@unittest.skipUnless(os.name == "posix", "Permission runtime requires POSIX flock")
class EvaluationTrialSubmissionTest(unittest.TestCase):
    def setUp(self):
        fixture.EvaluationLedgerTest.setUp(self)
        self.candidate, task = fixture.EvaluationLedgerTest.candidate_fixture(self)
        self.instance_doc = document("TaskInstance", {
            "task": task, "parameters": None, "background": {"prepare": [], "programs": {}, "checks": []},
        })
        self.instance = self.save(self.instance_doc, "training")
        self.ungranted = self.save(self.instance_doc, "evaluation-only")
        self.suite = self.save(document("TaskSuite", {"name": "training", "instances": [self.instance]}), "suite")
        self.invisible = self.save(read_definition(self.store, self.candidate)["document"], "invisible-candidate")
        other_task = self.save(read_definition(self.store, task)["document"], "other-task")
        other_candidate = read_definition(self.store, self.candidate)["document"]
        other_candidate["spec"]["implementations"][0]["task"] = other_task
        self.incompatible = self.save(other_candidate, "incompatible-candidate")
        self.options = {"initial": ["authored-input"]}
        program = {**self.function, "options_schema": {"type": "object"}}
        self.generator = self.save(document("CandidateGenerator", {"program": program, "options": self.options}), "generator")
        self.evaluation_doc = deepcopy(self.document)
        self.evaluation_doc["spec"].update(
            instances=[self.suite, self.ungranted],
            participants={"search": self.generator, "other": self.generator, "direct": self.candidate,
                          "incompatible": self.incompatible},
            trials={name: {"instances": [self.instance], "feedback": self.function, "feedback_schema": True}
                    for name in ("search", "other")},
        )
        self.backend = BackendDouble(self)
        self.backend.output = raw_output("true")
        self.runtime = document("RuntimeSettings", {
            "backends": {"local": self.backend.binding(self.store)},
            "participants": {name: {"generator": "local"} for name in ("search", "other")},
        })
        self.launch("evaluation")

    def save(self, doc, artifact):
        return register_definition(self.store, doc, artifact_id=artifact)["ref"]

    def launch(self, run_id, *limits):
        evaluation = deepcopy(self.evaluation_doc)
        evaluation["spec"]["budget"]["limits"] = list(limits)
        version = self.save(evaluation, run_id + "-definition")
        resolution = trial_service_resolution(self.store, evaluation_version=version, permission_backend=self.backend)
        allocate_evaluation(self.store, version, self.runtime, run_id=run_id, at=1)
        admit_evaluation(self.store, run_id, resolution={"generator_trial_service": resolution},
                         procedure_run_id=run_id + "-procedure", at=2)
        with database(self.store) as db, transaction(db):
            db.executemany(
                """INSERT INTO evaluation_actors
                   (run_id,evaluation_run_id,role,managed,participant,definition_version,definition_pointer,
                    options_json,resolution_json,admitted_at)
                   VALUES (?,?,'generator',0,?,?,'/spec/program',?,'{}',3)""",
                [(run_id + "-" + suffix, run_id, participant, self.generator, encode(self.options))
                 for suffix, participant in (("search", "search"), ("search-second", "search"), ("other", "other"))],
            )

    def frame(self, request_id="q", submission_id="s", **fields):
        return {"id": request_id, "method": "submit_trial",
                "params": {"request": {"submission_id": submission_id, "candidate": self.candidate,
                                       "instance": self.instance, **fields}}}

    def prepare(self, frame, actor="evaluation-search"):
        journal_id = accept_trial_service_request(self.store, actor, frame)["journal_id"]
        proof = admit_trial_service_permission(self.store, actor, journal_id, permission_backend=self.backend)
        if proof is not None:
            run_computation(self.store, proof["computation_id"], backend=self.backend)
        return journal_id

    def submit(self, frame, actor="evaluation-search"):
        return admit_trial_submission(self.store, actor, self.prepare(frame, actor))

    def count(self, run="evaluation"):
        with database(self.store) as db:
            return db.execute("SELECT COUNT(*) FROM evaluation_trial_submissions WHERE evaluation_run_id=?", (run,)).fetchone()[0]

    def test_authentication_and_exact_permissions_proof(self):
        frame = self.frame()
        actor = "evaluation-search"
        generic = accept_request(self.store, channel="service", scope_id=actor, actor_run_id=actor,
                                 request_id=frame["id"], method=frame["method"], params=frame["params"])
        with self.assertRaisesRegex(ValueError, "authenticated service receipt"):
            accept_trial_service_request(self.store, actor, frame)
        with self.assertRaisesRegex(ValueError, "authenticated service receipt"):
            admit_trial_submission(self.store, actor, generic["journal_id"])
        with self.assertRaisesRegex(ValueError, "reserved"):
            save_request_progress(self.store, generic["journal_id"], {"generator_trial_service": {}})
        with self.assertRaisesRegex(ValueError, "CandidateGenerator"):
            accept_trial_service_request(self.store, "evaluation-procedure", frame)

        frame["id"] = "authenticated"
        journal = accept_trial_service_request(self.store, actor, frame)
        journal_id = journal["journal_id"]
        with self.assertRaisesRegex(ValueError, "bound permissions computation"):
            admit_trial_submission(self.store, actor, journal_id)
        with self.assertRaisesRegex(ValueError, "owned by the trial ledger"):
            reconcile_request(self.store, journal_id, {"outcome": "ok", "value": {}})
        with self.assertRaisesRegex(ValueError, "protected service admission"):
            admit_computation(self.store, "evaluation", purpose="permissions", owner_version=self.version,
                              function_pointer="/spec/permissions", cause_key="generator-trial-service:" + journal_id + ":permissions",
                              input={}, resolution={}, cause_journal_id=journal_id)
        proof = admit_trial_service_permission(self.store, actor, journal_id, permission_backend=self.backend)
        self.assertEqual(proof["input"], {"principal": {"role": "generator", "run_id": actor, "participant": "search"},
                                          "service": frame["method"], "arguments": frame["params"]})
        self.assertEqual(proof["cause_journal_id"], journal_id)
        with self.assertRaisesRegex(ValueError, "authenticated Generator"):
            admit_trial_submission(self.store, "evaluation-search-second", journal_id)
        pending = admit_trial_submission(self.store, actor, journal_id)
        self.assertEqual(pending["outcome"], "unconfirmed")
        self.assertEqual(self.count(), 0)
        run_computation(self.store, proof["computation_id"], backend=self.backend)
        self.assertEqual(admit_trial_submission(self.store, actor, journal_id)["outcome"], "ok")

    def test_false_and_nonboolean_permissions_are_terminal_denials(self):
        for index, output in enumerate(("false", "1", "null", "invalid")):
            self.backend.output = raw_output(output)
            result = self.submit(self.frame(str(index), str(index)))
            self.assertEqual(result["outcome"], "rejected")
            self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertEqual(self.count(), 0)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions WHERE submission_id NOT LIKE 'function:%'").fetchone()[0], 0)

    def test_fixed_backend_and_proof_input_are_checked_before_admission(self):
        actor = "evaluation-search"
        journal_id = accept_trial_service_request(self.store, actor, self.frame())["journal_id"]
        fixed = self.backend.config
        self.backend.config = "changed"
        with patch.object(self.backend, "prepare", wraps=self.backend.prepare) as prepare:
            with self.assertRaisesRegex(ValueError, "fixed Evaluation contract"):
                admit_trial_service_permission(self.store, actor, journal_id, permission_backend=self.backend)
            prepare.assert_not_called()
        self.backend.config = fixed
        proof = admit_trial_service_permission(self.store, actor, journal_id, permission_backend=self.backend)
        run_computation(self.store, proof["computation_id"], backend=self.backend)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_computations SET function_pointer='/spec/report/aggregate' WHERE computation_id=?",
                       (proof["computation_id"],))
        with self.assertRaisesRegex(ValueError, "different TrialRequest"):
            admit_trial_submission(self.store, actor, journal_id)
        self.assertEqual(self.count(), 0)

    def test_trialgrant_membership_candidate_visibility_and_task(self):
        for index, fields, code in [
            (1, {"instance": self.ungranted}, "trial_not_granted"),
            (2, {"candidate": self.incompatible}, "candidate_incompatible"),
            (3, {"candidate": self.invisible}, "candidate_unavailable"),
            (4, {"candidate": self.generator}, "candidate_incompatible"),
            (5, {"principal": "evaluation-other"}, "invalid_params"),
        ]:
            result = self.submit(self.frame(str(index), str(index), **fields))
            self.assertEqual(result["error"]["code"], code)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.submit(self.frame())["outcome"], "ok")

    def test_retries_freeze_each_sdk_result_and_scope_current_reads(self):
        actor = "evaluation-search"
        original = self.frame()
        initial_journal = self.prepare(original)
        first = admit_trial_submission(self.store, actor, initial_journal)
        self.assertEqual(first, {"outcome": "ok", "value": {
            "submission_id": "s", "status": "accepted", "uncertainty": False,
            "cancel_requested": False, "measurement_ids": [],
        }})
        running = {**first["value"], "status": "running"}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id='s'", (encode(running),))
        self.assertEqual(admit_trial_submission(self.store, actor, initial_journal), first)
        self.assertEqual(self.submit(self.frame("retry")), {"outcome": "ok", "value": running})
        self.assertEqual(read_trial(self.store, actor, "s"), running)
        self.assertEqual(read_trials(self.store, actor, ["s", "s"]), [running, running])
        for foreign in ("evaluation-search-second", "evaluation-other"):
            with self.assertRaisesRegex(ValueError, "^Unknown trial submission"):
                read_trial(self.store, foreign, "s")
            result = self.submit(self.frame("retry"), foreign)
            self.assertEqual(result["error"], {"code": "identity_conflict", "message": "Submission identity is already in use.",
                                               "details": None})
        with self.assertRaises(IdentityConflict):
            accept_trial_service_request(self.store, actor, self.frame(candidate=self.invisible))
        self.assertEqual(self.submit(self.frame("changed", candidate=self.invisible))["error"]["code"], "identity_conflict")
        self.launch("different")
        self.assertEqual(self.submit(self.frame(), "different-search")["error"]["code"], "identity_conflict")
        self.assertEqual(self.count("different"), 0)
        self.assertEqual(self.count(), 1)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET activity_ended_at=10 WHERE run_id=?", (actor,))
        self.assertEqual(read_trial(self.store, actor, "s"), running)
        self.assertEqual(admit_trial_submission(self.store, actor, initial_journal), first)

    def test_finish_blocks_new_trials_with_already_finished_permissions(self):
        actor = "evaluation-search"
        journal = self.prepare(self.frame())
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET finished_candidates_json='[]' WHERE run_id=?", (actor,))
        result = admit_trial_submission(self.store, actor, journal)
        self.assertEqual(result["error"]["code"], "activity_ended")
        self.assertEqual(self.count(), 0)

    def test_trial_count_has_evaluation_and_participant_scopes(self):
        self.launch("quota", {"meter": "trial_count", "limit": 2, "enforcement": "hard"},
                    {"meter": "trial_count", "limit": 1, "participant": "search", "enforcement": "admission"})
        self.assertEqual(self.submit(self.frame("1", "A"), "quota-search")["outcome"], "ok")
        self.assertEqual(self.submit(self.frame("2", "A"), "quota-search")["outcome"], "ok")
        self.assertEqual(self.submit(self.frame("3", "B"), "quota-search-second")["error"]["code"], "budget_exhausted")
        self.assertEqual(self.submit(self.frame("4", "C"), "quota-other")["outcome"], "ok")
        self.assertEqual(self.submit(self.frame("5", "D"), "quota-other")["error"]["code"], "budget_exhausted")
        self.assertEqual(self.count("quota"), 2)

    def test_concurrent_last_unit_and_concurrent_exact_retry(self):
        for same in (False, True):
            run = f"race-{same}"
            self.launch(run, {"meter": "trial_count", "limit": 1, "enforcement": "hard"})
            actor = run + "-search"
            options = [self.prepare(self.frame("q-left", run + "-left"), actor),
                       self.prepare(self.frame("q-right", run + ("-left" if same else "-right")), actor)]
            gate = Barrier(2)
            def finish(journal):
                gate.wait(10)
                return admit_trial_submission(self.store, actor, journal)
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(finish, options))
            self.assertEqual(sorted(result["outcome"] for result in results), ["ok", "ok" if same else "rejected"])
            self.assertEqual(self.count(run), 1)
            if same:
                self.assertEqual(*results)
            else:
                self.assertEqual(next(item["error"]["code"] for item in results if item["outcome"] == "rejected"), "budget_exhausted")

    def test_failing_terminal_write_rolls_back_trial_and_count(self):
        journal = self.prepare(self.frame())
        with patch("optpilot._evaluation_trials._reconcile_request", side_effect=sqlite3.OperationalError("injected")):
            with self.assertRaises(sqlite3.OperationalError):
                admit_trial_submission(self.store, "evaluation-search", journal)
        self.assertEqual(self.count(), 0)
        self.assertIsNone(lookup_request(self.store, journal)["terminal"])
        self.assertEqual(admit_trial_submission(self.store, "evaluation-search", journal)["outcome"], "ok")
        self.assertEqual(self.count(), 1)
