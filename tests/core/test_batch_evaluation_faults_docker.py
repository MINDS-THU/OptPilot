"""Opt-in failure branches through actual procedure/Adapter hosts and Docker.

Each case changes separately saved FunctionRefs and definitions. The original
simulator bytes remain unchanged; no business result, permission, execution or
control acknowledgement is supplied by a test double.
"""

from copy import deepcopy
import json
import os
import unittest

import test_batch_evaluation_docker as real_fixture
from optpilot._evaluation_computations import read_computation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual batch fault tests")
class BatchEvaluationFaultsDockerTests(unittest.TestCase):
    def setUp(self):
        self.f = real_fixture.BatchEvaluationDockerTests()
        self.f.setUp()
        # Reuse only real setup/cleanup helpers; the successful Evaluation tests
        # are not inherited or silently run by this module.
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store

    def configure_fault(self, kind):
        source = self.f.root / "fault-function"
        source.mkdir()
        body = {
            "context_exception": "raise RuntimeError('intentional context exception')\n",
            "context_schema": "print('0')\n",
            "candidate_permissions": "print(json.dumps(value['principal']['role'] != 'candidate'))\n",
            "map_schema": "print(json.dumps('not operation arguments'))\n",
        }[kind]
        (source / "fault.py").write_text("import json,sys\nvalue=json.load(sys.stdin)\n" + body)
        function = {"source": freeze_directory(self.store, source), "command": ["python", "fault.py"]}
        documents = deepcopy(self.f.fixture["documents"])

        def save(name, document):
            return register_definition(self.store, document, artifact_id="actual-fault:" + kind + ":" + name)["ref"]

        task = documents["task"]
        if kind.startswith("context_"):
            task["spec"]["context"]["project"] = function
        elif kind == "map_schema":
            task["spec"]["decisions"]["dispatch"]["map"] = function
        task_ref = save("task", task)
        instance = documents["instance"]
        instance["spec"]["task"] = task_ref
        instance_ref = save("instance", instance)
        participants = {}
        for name in ("shortest_first", "longest_first"):
            candidate = documents[name]
            candidate["spec"]["implementations"][0]["task"] = task_ref
            participants[name] = save(name, candidate)
        evaluation = documents["evaluation"]
        evaluation["spec"].update(instances=[instance_ref], participants=participants,
            assignments=[{"participant": name, "instances": [instance_ref]} for name in participants])
        evaluation["spec"]["procedure_options"].update(task=task_ref, instance=instance_ref)
        if kind == "candidate_permissions":
            evaluation["spec"]["permissions"] = function
        self.f.launch["evaluation"] = save("evaluation", evaluation)
        self.kind = kind

    def run_fault(self):
        self.f.open()
        result = self.f.finish()
        self.assertIsNotNone(result["run"]["sealed_at"])
        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            procedure = db.execute("SELECT state_json FROM evaluation_actors WHERE role='procedure'").fetchone()
            measurements = [row[0] for row in db.execute("SELECT measurement_id FROM evaluation_measurements")]
            assignments = [dict(row) for row in db.execute("SELECT * FROM evaluation_control_assignments")]
            candidates = [dict(row) for row in db.execute("SELECT * FROM evaluation_candidate_runs")]
            connections = [dict(row) for row in db.execute("SELECT * FROM evaluation_connections")]
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            computations = [row[0] for row in db.execute("SELECT computation_id FROM evaluation_computations")]
            calls = [dict(row) for row in db.execute("SELECT * FROM evaluation_calls")]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions WHERE submission_id LIKE 'batch:%'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE channel='adapter' AND method='submit_call'").fetchone()[0], 0)
        # The actual fixture procedure rejects failed measurements/scores; it
        # must not be overwritten with success merely to finish cleanup.
        self.assertEqual(json.loads(procedure[0])["status"], "failed")
        self.assertEqual(len(measurements), 1)
        measurement = read_measurement(self.store, measurements[0])
        self.assertIsNotNone(measurement["start"])
        self.assertIsNotNone(measurement["end"])
        self.assertTrue(assignments)
        self.assertTrue(all(not row["active"] and row["pending_journal_id"] is None
                            and row["confirmed_boundary_json"] is not None for row in assignments))
        self.assertTrue(candidates)
        self.assertTrue(all(row["closed_at"] is not None for row in candidates))
        self.assertEqual(len(connections), 1)
        self.assertIsNotNone(connections[0]["disconnected_at"])
        self.assertIsNotNone(connections[0]["termination_confirmed_at"])
        self.assertTrue(all(score["status"] != "complete" for score in scores))
        saved = [read_computation(self.store, identity) for identity in computations]
        self.assertTrue(saved)
        self.assertTrue(all(item["finished_at"] is not None and len(item["attempts"]) == 1 for item in saved))
        # Actual FunctionRef invocations have native execution evidence even
        # though the denied/invalid branch never submits the original simulator.
        for item in saved:
            execution = read_execution(self.store, item["attempts"][0])
            self.assertIsNotNone(execution["backend_execution_id"])
            self.assertEqual(execution["result"]["status"], "available")
        return measurement, calls, saved

    def test_context_exception_never_submits_on_start_and_closes_failed_measurement(self):
        self.configure_fault("context_exception")
        measurement, calls, computations = self.run_fault()
        self.assertEqual(measurement["status"], "failed")
        self.assertEqual(calls, [])
        context = next(item for item in computations if item["purpose"] == "context")
        self.assertIsNotNone(context["error"])
        self.assertIsNone(measurement["context_computation_id"])
        execution = read_execution(self.store, context["attempts"][0])
        self.assertIn("intentional context exception", execution["result"]["value"]["stderr"])

    def test_schema_invalid_context_retains_zero_and_validation_evidence_without_on_start(self):
        self.configure_fault("context_schema")
        measurement, calls, computations = self.run_fault()
        self.assertEqual(measurement["status"], "failed")
        self.assertEqual(calls, [])
        context = next(item for item in computations if item["purpose"] == "context")
        self.assertEqual(context["output"], 0)
        self.assertIsNone(context["error"])
        self.assertIsNone(measurement["context_computation_id"])
        with database(self.store) as db:
            issues = [read_json(db, row[0]) for row in db.execute(
                "SELECT evidence_blob FROM evaluation_evidence_issues WHERE kind='batch_measurement_failure'")]
        self.assertTrue(any(item.get("computation_id") == context["computation_id"] and item.get("issues") for item in issues))

    def test_candidate_permission_denial_never_calls_original_simulator(self):
        self.configure_fault("candidate_permissions")
        measurement, calls, computations = self.run_fault()
        self.assertEqual(measurement["status"], "completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["state_json"])["status"], "rejected")
        self.assertEqual(json.loads(calls[0]["execution_ids_json"]), [])
        denied = next(item for item in computations if item["purpose"] == "call_permissions")
        self.assertIs(denied["output"], False)
        self.assertIsNone(denied["error"])
        self.assertEqual(denied["input"]["principal"]["role"], "candidate")

    def test_mapping_schema_failure_never_calls_original_simulator(self):
        self.configure_fault("map_schema")
        measurement, calls, computations = self.run_fault()
        self.assertEqual(measurement["status"], "completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["state_json"])["status"], "rejected")
        self.assertEqual(json.loads(calls[0]["execution_ids_json"]), [])
        mapped = next(item for item in computations if item["purpose"] == "call_map")
        self.assertEqual(mapped["output"], "not operation arguments")
        self.assertIsNone(mapped["error"])
        self.assertFalse(any(item["purpose"] == "call_permissions" for item in computations))


if __name__ == "__main__":
    unittest.main()
