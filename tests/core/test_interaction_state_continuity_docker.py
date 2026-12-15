"""Verify isolation and explicitly reused program state in actual measurements."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from _interaction_real_fixture import build_interactive_job_shop, closed
from interactive_job_shop_fixture import FIXTURE
import test_interaction_evaluation_docker as baseline
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


def build_state_continuity(store, candidate_backend_binding):
    fixture = build_interactive_job_shop(store, candidate_backend_binding=candidate_backend_binding)
    documents = fixture["documents"]
    with tempfile.TemporaryDirectory() as work:
        staged = Path(work)
        for label, script in (("candidate", "controller.py"), ("procedure", "procedure.py"), ("functions", "functions.py")):
            target = staged / label
            target.mkdir()
            shutil.copyfile(FIXTURE / "state-continuity" / script, target / script)
        shutil.copyfile(FIXTURE / "reward-stop" / "procedure" / "procedure.py", staged / "procedure" / "driver.py")
        sources = {path.name: freeze_directory(store, path) for path in staged.iterdir()}

    def save(kind, spec):
        return register_definition(store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec},
                                   artifact_id="state-continuity:" + kind)["ref"]

    speed_source = {"kind": "calls", "name": "set_speed", "take": "history", "window": "measurement",
                    "origin": "measurement"}
    task = deepcopy(documents["task"]["spec"])
    task["decisions"].pop("dispatching")
    task["score"] = {"sources": {"speed": speed_source},
                     "compute": {"source": sources["functions"], "command": ["python3", "functions.py", "score"]},
                     "schema": closed({"speeds": {"type": "array", "items": {"type": "number"}}}),
                     "interpretation": {"objectives": {}, "constraints": []}}
    task["stop"] = {"sources": {"speed": speed_source},
                    "compute": {"source": sources["functions"], "command": ["python3", "functions.py", "stop"]},
                    "schedule": {"on": [{"kind": "call", "name": "set_speed", "origin": "measurement"}]}}
    task_ref = save("Task", task)
    instance_ref = save("TaskInstance", {**documents["instance"]["spec"], "task": task_ref})
    candidate_ref = save("Candidate", {"implementations": [{"task": task_ref, "bindings": {"controller": {
        "kind": "program", "decisions": ["speed"], "options": None,
        "program": {"source": sources["candidate"], "command": ["python3", "controller.py"], "options_schema": {"type": "null"}},
    }}}]})
    evaluation = deepcopy(documents["evaluation"]["spec"])
    evaluation["instances"] = [instance_ref]
    evaluation["participants"] = {"controller": candidate_ref}
    evaluation["assignments"] = [{"participant": "controller", "instances": [instance_ref]}]
    evaluation["procedure"].update(source=sources["procedure"])
    evaluation["procedure_options"].update(task=task_ref, instance=instance_ref)
    return {"evaluation": save("Evaluation", evaluation), "runtime": fixture["runtime"],
            "initialization_schema": fixture["initialization_schema"]}


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual Candidate state continuity")
class StateContinuityDockerTests(unittest.TestCase):
    open = baseline.InteractionEvaluationDockerTests.open
    cleanup = baseline.InteractionEvaluationDockerTests.cleanup

    def test_explicit_reuse_preserves_program_state_and_fresh_run_starts_clean(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-candidate-state-e2e-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.functions = DockerExecutionBackend(self.root / "functions", resource_store=self.store, image_id=self.image,
                                                timeout_seconds=20, max_output_bytes=65536)
        self.procedure = LocalProcedureBackend(self.root / "procedure", resource_store=self.store)
        self.candidates = CandidateDockerBackend(self.root / "candidates", resource_store=self.store,
                                                 image_id=self.image, timeout_seconds=1200)
        self.launch = {**build_state_continuity(self.store, self.candidates.binding), "run_id": "state-continuity"}
        self.open()
        deadline = time.monotonic() + 1200
        while True:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                break
            if time.monotonic() >= deadline:
                self.fail(f"State continuity Evaluation did not seal: {result['blockers']} at {self.root}")
            time.sleep(.03)

        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            measurement_ids = [row[0] for row in db.execute("SELECT measurement_id FROM evaluation_measurements ORDER BY rowid")]
            call_ids = [row[0] for row in db.execute("SELECT call_id FROM evaluation_calls ORDER BY rowid")]
            executions = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=? ORDER BY rowid",
                                                          (self.candidates.backend_id,))]
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            starts = [message["payload"]["program_run_id"] for row in db.execute(
                "SELECT envelope_blob FROM evaluation_program_messages WHERE direction='outbound' ORDER BY rowid")
                if (message := read_json(db, row[0]))["payload"]["type"] == "program_started"]
        measurements = [read_measurement(self.store, identity) for identity in measurement_ids]
        first, reused, fresh = [measurement["candidate_run_id"] for measurement in measurements]
        self.assertEqual(first, reused)
        self.assertNotEqual(first, fresh)
        self.assertEqual([measurement["status"] for measurement in measurements], ["completed"] * 3)
        calls = [read_call(self.store, identity) for identity in call_ids]
        self.assertEqual([call["measurement_id"] for call in calls], measurement_ids)
        self.assertEqual([call["submission_id"] for call in calls], ["speed-1", "speed-2", "speed-1"])
        self.assertEqual([call["state"]["result"]["speed"] for call in calls], [1, 2, 1])
        self.assertEqual([call["actor_run_id"] for call in calls], [starts[0], starts[0], starts[1]])
        self.assertEqual(len(executions), 2)
        self.assertEqual(len({execution["backend_execution_id"] for execution in executions}), 2)
        for measurement, execution in zip(measurements, (executions[0], executions[0], executions[1])):
            use, = [use for use in measurement["execution_use"] if use["execution_id"] == execution["execution_id"]]
            self.assertIn("end", use)
        score, = scores
        self.assertEqual(score["measurement_ids"], measurement_ids)
        self.assertEqual(score["value"], {"speeds": [1, 2, 1]})
