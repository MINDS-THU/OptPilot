"""Run PR08 Generator trials and independent final assessment in real containers."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from _interaction_real_fixture import closed
from interactive_job_shop_fixture import FIXTURE, INITIAL, INITIALIZATION_SCHEMA, register_interactive_environment
import test_interaction_evaluation_docker as baseline
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def build_generator_evaluation(store, generator_binding):
    environment = register_interactive_environment(store)
    fixture = FIXTURE / "generator-evaluation"
    sources = {role: freeze_directory(store, fixture / role) for role in ("function", "generator", "procedure")}

    def save(kind, identity, spec):
        document = {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}
        return register_definition(store, document, artifact_id="real-generator:" + identity)["ref"]

    def function(name):
        return {"source": sources["function"], "command": ["python3", "functions.py", name]}

    projection = {"sources": {}, "project": function("context"), "schema": {"type": "null"}}
    speed = {"kind": "calls", "name": "set_speed", "take": "history", "window": "measurement", "origin": "measurement"}
    task = save("Task", "speed", {
        "environment_interface": environment["interface"], "parameters": {"type": "null"}, "context": projection,
        "decisions": {"speed": {"operations": ["set_speed"], "arguments_scope": function("scope"),
            "value_schema": closed({"machine": {"const": "M1"}, "speed": {"type": "number"}}),
            "call_mode": "proactive", "observe": projection}},
        "stop": {"sources": {"speed": speed}, "compute": function("stop"),
                 "schedule": {"on": [{"kind": "call", "name": "set_speed", "origin": "measurement"}]}},
        "score": {"sources": {"speed": speed}, "compute": function("score"), "schema": {"type": "number"},
                  "interpretation": {"objectives": {"": "maximize"}, "constraints": []}},
    })
    instance = {"task": task, "parameters": None, "background": {"prepare": [], "checks": [], "programs": {}}}
    training = save("TaskInstance", "training", instance)
    final = save("TaskInstance", "final", instance)
    control_candidate = save("Candidate", "control-known-candidate", {"implementations": [{"task": task, "bindings": {
        "speed": {"kind": "value", "decision": "speed", "value": {"machine": "M1", "speed": 1.25},
                  "invoke": {"when": "on_start", "operation": "set_speed"}},
    }}]})
    ref = {"type": "string", "minLength": 1}
    generator_program = {"source": sources["generator"], "command": ["python3", "generator.py"],
                         "options_schema": closed({"mode": {"enum": ["search", "control"]},
                                                   "task": ref, "training": ref, "control_candidate": ref})}
    generators = {name: save("CandidateGenerator", name, {"program": generator_program,
        "options": {"mode": name, "task": task, "training": training, "control_candidate": control_candidate}})
                  for name in ("search", "control")}
    evaluation = save("Evaluation", "evaluation", {
        "instances": [training, final], "participants": {**generators, "reference": control_candidate},
        "assignments": [{"participant": "search", "instances": [final]}],
        "procedure": {"source": sources["procedure"], "command": ["python3", "procedure.py"],
                      "options_schema": closed({"initial": INITIALIZATION_SCHEMA, "task": ref, "training": ref, "final": ref})},
        "procedure_options": {"initial": deepcopy(INITIAL), "task": task, "training": training, "final": final},
        "environments": {"factory": environment["environment"]}, "permissions": function("permissions"),
        "trials": {name: {"instances": [training], "feedback": function("feedback"),
                          "feedback_schema": closed({"train_speed": {"type": "number"}})} for name in generators},
        "budget": {"limits": [{"meter": "trial_count", "limit": 2, "enforcement": "hard"},
                              {"meter": "trial_count", "limit": 2, "enforcement": "admission", "participant": "search"}]},
        "report": {},
    })
    runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": {
        "backends": {"generator": generator_binding(store)}, "participants": {name: {"generator": "generator"} for name in generators},
    }}
    return evaluation, runtime, training, final


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for the actual Generator Evaluation")
class GeneratorEvaluationDockerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-generator-e2e-"))
        self.store = self.root / "store"
        self.runner = None
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.addCleanup(baseline.InteractionEvaluationDockerTests.cleanup, self)
        self.functions, self.candidates, self.procedure = baseline.InteractionEvaluationDockerTests.providers(self)
        self.generators = CandidateDockerBackend(self.root / "generators", resource_store=self.store,
                                                 image_id=self.image, timeout_seconds=1200)
        self.addCleanup(self._cleanup_generators)

    def _cleanup_generators(self):
        with self.generators.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            job = self.generators.journal.read(submission)
            container = self.generators._inspect_container(job)
            if container is not None:
                result = self.generators._command(["container", "rm", "--force", container["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_two_generators_trial_feedback_and_final_score_seal(self):
        evaluation, runtime, training, final = build_generator_evaluation(self.store, self.generators.binding)
        self.runner = InteractionEvaluationRunner(self.store, evaluation, runtime, state_dir=self.root / "controller",
            candidate_backend=self.candidates, generator_backend=self.generators, procedure_backend=self.procedure,
            function_backend=self.functions, initialization_schema=INITIALIZATION_SCHEMA, run_id="real-generator-evaluation")
        deadline = time.monotonic() + 1200
        while True:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                break
            if time.monotonic() >= deadline:
                self.fail(f"Generator Evaluation did not seal: {result['blockers']} at {self.root}")
            time.sleep(.03)
        self.assertEqual(result["blockers"], [])

        with database(self.store) as db:
            actors = {row["participant"]: dict(row) for row in db.execute("SELECT * FROM evaluation_actors WHERE role='generator'")}
            procedure = json.loads(db.execute("SELECT state_json FROM evaluation_actors WHERE role='procedure'").fetchone()[0])
            trials = {row["submission_id"]: dict(row) for row in db.execute("SELECT * FROM evaluation_trial_submissions")}
            measurements = {row["purpose"]: dict(row) for row in db.execute("SELECT * FROM evaluation_measurements")}
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 2)
            feedback = {row["submission_id"]: (dict(row), read_json(db, row["feedback_input_blob"])) for row in db.execute(
                """SELECT c.*, a.feedback_succeeded FROM evaluation_trial_completions c
                   JOIN evaluation_trial_feedback_attempts a USING(submission_id)""")}
            request_results = {(row["scope_id"], row["request_id"]): json.loads(row["terminal_json"]) for row in db.execute(
                "SELECT * FROM evaluation_requests WHERE channel='service' AND terminal_json IS NOT NULL")}
            runs = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=? ORDER BY rowid",
                                                   (self.generators.backend_id,))]
            selection, = db.execute("SELECT * FROM evaluation_candidate_selections").fetchall()
            call_results = [json.loads(row[0]) for row in db.execute("SELECT state_json FROM evaluation_calls")]

        self.assertEqual(procedure["status"], "succeeded")
        self.assertEqual(set(actors), {"search", "control"})
        search, control = actors["search"], actors["control"]
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(row["backend_execution_id"] for row in runs))
        self.assertEqual(len({row["backend_execution_id"] for row in runs}), 2)
        self.assertEqual([json.loads(actor["state_json"])["status"] for actor in (search, control)], ["succeeded", "succeeded"])
        selected, = json.loads(search["finished_candidates_json"])
        self.assertEqual(json.loads(control["finished_candidates_json"]), [])
        self.assertEqual(selection["candidate_version"], selected)
        self.assertEqual(set(trials), {"slow", "fast"})
        self.assertEqual({row["actor_run_id"] for row in trials.values()}, {search["run_id"]})
        self.assertLess(trials["slow"]["accepted_at"], trials["fast"]["accepted_at"])
        self.assertLess(feedback["fast"][0]["admitted_at"], feedback["slow"][0]["admitted_at"])
        self.assertEqual({name: proof["feedback_succeeded"] for name, (proof, _) in feedback.items()}, {"fast": 1, "slow": 0})
        self.assertEqual(request_results[search["run_id"], "slow-initial"]["value"]["status"], "accepted")
        self.assertEqual(request_results[search["run_id"], "over-quota"]["error"]["code"], "budget_exhausted")
        self.assertEqual({request_results[control["run_id"], request]["outcome"]
                          for request in ("cross-read", "cross-poll", "cross-id")}, {"rejected"})
        self.assertEqual(set(measurements), {"trial", "final"})
        self.assertEqual(measurements["trial"]["trial_submission_id"], "fast")
        self.assertIsNone(measurements["final"]["trial_submission_id"])
        self.assertEqual(measurements["trial"]["task_instance_version"], training)
        self.assertEqual(measurements["final"]["task_instance_version"], final)
        self.assertNotEqual(measurements["trial"]["candidate_run_id"], measurements["final"]["candidate_run_id"])
        self.assertEqual([call["result"] for call in call_results], [{"machine": "M1", "speed": 1.25}] * 2)
        score_measurements = [item["measurement_id"] for item in feedback["fast"][1]["measurements"]]
        self.assertEqual(score_measurements, [measurements["trial"]["measurement_id"]])
        self.assertEqual(json.loads(trials["fast"]["current_result_json"])["feedback"], {"train_speed": 1.25})
        self.assertEqual(json.loads(trials["slow"]["current_result_json"])["error"], "Trial feedback could not be produced.")
        report_row, = result["report"]["rows"]
        self.assertEqual((report_row["participant"], report_row["status"]), ("search", "complete"))
        self.assertEqual(report_row["measurement_ids"], [measurements["final"]["measurement_id"]])
