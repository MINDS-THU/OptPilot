"""Exercise measurement-owned background control through real isolated programs."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from _interaction_real_fixture import closed
from interactive_job_shop_fixture import FIXTURE
from test_interaction_state_continuity_docker import build_state_continuity
import test_interaction_evaluation_docker as baseline
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_program_messages import read_program_messages
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def build_background_job_shop(store, binding):
    fixture = build_state_continuity(store, binding)

    def spec(ref):
        return read_definition(store, ref)["document"]["spec"]

    def save(kind, value):
        return register_definition(store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": value},
                                   artifact_id="background-job-shop:" + kind)["ref"]

    folder = FIXTURE / "background-program"
    with tempfile.TemporaryDirectory() as work:
        stage = Path(work)
        for name in ("candidate", "function", "procedure"):
            (stage / name).mkdir()
        shutil.copyfile(folder / "controller.py", stage / "candidate" / "controller.py")
        shutil.copyfile(folder / "functions.py", stage / "function" / "functions.py")
        shutil.copyfile(folder / "procedure.py", stage / "procedure" / "procedure.py")
        shutil.copyfile(FIXTURE / "reward-stop" / "procedure" / "procedure.py", stage / "procedure" / "driver.py")
        sources = {path.name: freeze_directory(store, path) for path in stage.iterdir()}

    def function(name):
        return {"source": sources["function"], "command": ["python3", "functions.py", name]}

    evaluation = spec(fixture["evaluation"])
    task = spec(evaluation["procedure_options"]["task"])
    task["stop"] = {"sources": {"speed": {"kind": "calls", "name": "set_speed", "take": "history", "window": "system",
                                         "origin": "system", "missing": "pass"}}, "compute": function("stop"),
                    "schedule": {"at_start": True, "on": [{"kind": "call", "name": "set_speed", "origin": "system"}]}}
    task_ref = save("Task", task)
    instance = spec(evaluation["procedure_options"]["instance"])
    instance["task"] = task_ref
    decision = deepcopy(task["decisions"]["speed"])
    decision.pop("response")
    decision.update(map=function("map"), arguments_scope=function("scope"), value_schema=closed({"speed": {"type": "number"}}))
    instance["background"]["programs"] = {"line/M2": {"program": {"source": sources["candidate"],
        "command": ["python3", "controller.py"], "options_schema": {"type": "null"}}, "options": None,
        "decision": decision, "context": {"sources": {}, "project": function("context"),
                                          "schema": closed({"machine": {"const": "M2"}})}}}
    instance_ref = save("TaskInstance", instance)
    candidate = spec(evaluation["participants"]["controller"])
    candidate["implementations"][0]["task"] = task_ref
    evaluation["participants"] = {"controller": save("Candidate", candidate)}
    evaluation["instances"] = [instance_ref]
    evaluation["assignments"] = [{"participant": "controller", "instances": [instance_ref]}]
    evaluation["permissions"] = function("permissions")
    evaluation["procedure"].update(source=sources["procedure"])
    evaluation["procedure_options"].update(task=task_ref, instance=instance_ref)
    return {**fixture, "evaluation": save("Evaluation", evaluation)}


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual background control")
class BackgroundProgramDockerTests(unittest.TestCase):
    def _cleanup_background(self):
        with self.background.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            job = self.background.journal.read(submission)
            container = self.background._inspect_container(job)
            if container is not None:
                result = self.background._command(["container", "rm", "--force", container["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_background_and_candidate_hold_distinct_authority_until_handoff(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-background-e2e-"))
        self.store = self.root / "store"
        self.runner = None
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.addCleanup(baseline.InteractionEvaluationDockerTests.cleanup, self)
        self.functions, self.candidates, self.procedure = baseline.InteractionEvaluationDockerTests.providers(self)
        self.background = CandidateDockerBackend(self.root / "background", resource_store=self.store,
                                                 image_id=self.image, timeout_seconds=900)
        self.addCleanup(self._cleanup_background)
        launch = build_background_job_shop(self.store, self.candidates.binding)
        self.runner = InteractionEvaluationRunner(self.store, launch["evaluation"], launch["runtime"],
            state_dir=self.root / "controller", candidate_backend=self.candidates, background_backend=self.background,
            procedure_backend=self.procedure, function_backend=self.functions, initialization_schema=launch["initialization_schema"],
            run_id="background-job-shop")
        deadline = time.monotonic() + 1200
        while True:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                break
            if time.monotonic() >= deadline:
                self.fail(f"Background Evaluation did not seal: {result['blockers']} at {self.root}")
            time.sleep(.03)

        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            actors = {row["role"]: dict(row) for row in db.execute("SELECT * FROM evaluation_actors")}
            executions = {row["backend_id"]: dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id IN (?,?)",
                                                                           (self.background.backend_id, self.candidates.backend_id))}
            measurement_id, = db.execute("SELECT measurement_id FROM evaluation_measurements").fetchone()
            call_ids = [row[0] for row in db.execute("SELECT call_id FROM evaluation_calls")]
            proof = [dict(row) for row in db.execute("SELECT * FROM evaluation_computations WHERE purpose='background_context'")]
            join_context = read_json(db, proof[0]["input_blob"])["context"]
        measurement = read_measurement(self.store, measurement_id)
        self.assertEqual((measurement["status"], measurement["closing_reason"]), ("completed", "task_stop"))
        self.assertIsNone(join_context["measurement_start"])
        self.assertIsNone(join_context["measurement_end"])
        self.assertEqual(len(proof), 1)
        self.assertIn("/line~1M2/", proof[0]["function_pointer"])
        calls = {call["principal"]["role"]: call for call in (read_call(self.store, identity) for identity in call_ids)}
        self.assertEqual(len(call_ids), 2)
        for role, arguments in (("background", {"machine": "M2", "speed": 1.5}), ("candidate", {"machine": "M1", "speed": 1})):
            self.assertEqual(calls[role]["actor_run_id"], actors[role]["run_id"])
            self.assertEqual(calls[role]["state"]["result"], arguments)
            self.assertEqual(calls[role]["state"]["status"], "succeeded")
        background = actors["background"]
        candidate = actors["candidate"]
        self.assertNotEqual(background["run_id"], candidate["run_id"])
        self.assertEqual(background["measurement_id"], measurement_id)
        for backend in (self.background, self.candidates):
            execution = executions[backend.backend_id]
            use, = [item for item in measurement["execution_use"] if item["execution_id"] == execution["execution_id"]]
            self.assertIn("end", use)
        self.assertNotEqual(executions[self.background.backend_id]["backend_execution_id"],
                            executions[self.candidates.backend_id]["backend_execution_id"])
        background_messages = read_program_messages(self.store, background["run_id"], direction="outbound")
        candidate_messages = read_program_messages(self.store, candidate["run_id"], direction="outbound")
        joined, = [m for m in background_messages if m["envelope"]["payload"]["type"] == "background_started"]
        ended, = [m for m in background_messages if m["envelope"]["payload"]["type"] == "background_ended"]
        self.assertLess(joined["first_recorded_at"], measurement["start"]["wall_time"])
        self.assertLess(joined["sequence"], ended["sequence"])
        self.assertTrue(all(not item["active"] and item["pending_journal_id"] is None for item in measurement["assignments"]))
        self.assertNotIn("background_started", [m["envelope"]["payload"]["type"] for m in candidate_messages])
        self.assertIn(json.loads(background["state_json"])["status"], ("succeeded", "cancelled"))
