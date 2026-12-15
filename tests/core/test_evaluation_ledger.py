"""Launch identities are durable facts, not evidence that a program has run."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest

from optpilot._evaluation_store import IdentityConflict, put_json, read_json
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._experiment_store import database, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import (
    admit_candidate, admit_evaluation, allocate_evaluation, read_actor, read_candidate_run,
    read_evaluation, reject_evaluation,
    record_actor_state,
)


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


class EvaluationLedgerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "entry.py").write_text("raise RuntimeError('ledger tests must not execute this program')\n")
        directory = freeze_directory(self.store, source)
        function = {"source": directory, "command": ["python", "entry.py"]}
        self.function = function
        self.document = document("Evaluation", {
            "instances": [], "participants": {}, "assignments": [], "environments": {},
            "procedure": dict(function, options_schema={"type": "null"}), "procedure_options": None,
            "permissions": function, "trials": {}, "budget": {"limits": []}, "report": {},
        })
        self.version = register_definition(self.store, self.document, artifact_id="evaluation")["ref"]
        self.runtime = document("RuntimeSettings", {"backends": {}, "participants": {}})

    def allocate(self, **kwargs):
        return allocate_evaluation(self.store, self.version, self.runtime, **kwargs)

    def test_allocation_freezes_inputs_without_admission_or_program(self):
        run = self.allocate(run_id="run-1", at=10)
        self.assertEqual(run["evaluation"], self.version)
        self.assertEqual(run["runtime"], self.runtime["spec"])
        self.assertEqual(run["allocated_at"], 10)
        for field in ("admitted_at", "launch_rejected_at", "procedure_run_id", "activity_ended_at", "sealed_at"):
            self.assertIsNone(run[field])
        self.assertEqual(read_evaluation(self.store, "run-1"), run)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_actors").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_explicit_handle_retries_new_handle_means_independent_run(self):
        first = self.allocate(run_id="run-1", at=10)
        self.assertEqual(self.allocate(run_id="run-1", at=999), first)
        second = self.allocate(at=11)
        third = self.allocate(at=11)
        self.assertNotEqual(second["id"], third["id"])
        self.assertNotEqual(second["id"], first["id"])

    def test_changed_launch_identity_commits_conflict_evidence_only(self):
        original = self.allocate(run_id="run-1", at=10)
        other = register_definition(self.store, self.document, artifact_id="another-evaluation")["ref"]
        with self.assertRaises(IdentityConflict) as caught:
            allocate_evaluation(self.store, other, self.runtime, run_id="run-1", at=11)
        self.assertEqual(read_evaluation(self.store, "run-1"), original)
        with database(self.store) as db:
            issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (caught.exception.issue_id,)).fetchone()
            evidence = read_json(db, issue["evidence_blob"])
            self.assertEqual(evidence["original"]["evaluation"], self.version)
            self.assertEqual(evidence["attempted"]["evaluation"], other)

    def test_admission_allocates_one_procedure_and_freezes_resolution(self):
        self.allocate(run_id="run-1", at=10)
        admitted = admit_evaluation(self.store, "run-1", resolution={"runtime": "fixed-runtime"},
                                    procedure_run_id="procedure-1", at=12)
        self.assertEqual(admitted["admitted_at"], 12)
        self.assertEqual(admitted, admit_evaluation(self.store, "run-1", resolution={"runtime": "fixed-runtime"}, at=20))
        actor = read_actor(self.store, "procedure-1")
        self.assertEqual(actor["role"], "procedure")
        self.assertEqual(actor["definition_version"], self.version)
        self.assertEqual(actor["definition_pointer"], "/spec/procedure")
        self.assertEqual(actor["admitted_at"], 12)
        self.assertIsNone(actor["state"])
        self.assertIsNone(actor["options"])
        with self.assertRaises(IdentityConflict):
            admit_evaluation(self.store, "run-1", resolution={"runtime": "different"}, at=30)
        self.assertEqual(read_evaluation(self.store, "run-1"), admitted)

    def test_actor_identity_cannot_move_between_evaluations(self):
        self.allocate(run_id="one", at=1)
        self.allocate(run_id="two", at=1)
        admit_evaluation(self.store, "one", resolution={}, procedure_run_id="shared", at=2)
        with self.assertRaises(IdentityConflict):
            admit_evaluation(self.store, "two", resolution={}, procedure_run_id="shared", at=2)
        self.assertEqual(read_actor(self.store, "shared")["evaluation_run_id"], "one")
        self.assertIsNone(read_evaluation(self.store, "two")["admitted_at"])

    def test_rejection_does_not_start_clock_and_is_not_replaced_by_admission(self):
        self.allocate(run_id="one", at=1)
        rejected = reject_evaluation(self.store, "one", "isolation unavailable", at=2)
        self.assertIsNone(rejected["admitted_at"])
        self.assertEqual(rejected["launch_rejected_at"], 2)
        self.assertEqual(rejected, reject_evaluation(self.store, "one", "isolation unavailable", at=3))
        with self.assertRaises(IdentityConflict):
            reject_evaluation(self.store, "one", "new reason", at=3)
        with self.assertRaisesRegex(ValueError, "was rejected"):
            admit_evaluation(self.store, "one", resolution={}, at=3)
        self.allocate(run_id="admitted", at=1)
        admit_evaluation(self.store, "admitted", resolution={}, at=2)
        with self.assertRaisesRegex(ValueError, "cannot be rewritten"):
            reject_evaluation(self.store, "admitted", "later failure", at=3)

    def test_invalid_launch_links_do_not_leave_partial_allocation(self):
        invalid = document("RuntimeSettings", {"backends": {}, "participants": {"unknown": {}}})
        with self.assertRaisesRegex(ValueError, "participant"):
            allocate_evaluation(self.store, self.version, invalid, run_id="bad")
        with self.assertRaisesRegex(ValueError, "Unknown Evaluation run"):
            read_evaluation(self.store, "bad")
        with self.assertRaisesRegex(ValueError, "Expected Evaluation"):
            interface = register_definition(self.store, document("EnvironmentInterface", {"operations": {}, "events": {}}), artifact_id="iface")
            allocate_evaluation(self.store, interface["ref"], self.runtime, run_id="bad-kind")

    def test_time_validation_and_preallocation_order(self):
        for value in (True, "now", float("inf"), float("nan"), 10**1000):
            with self.subTest(value=type(value)), self.assertRaises(ValueError):
                self.allocate(at=value)
        self.allocate(run_id="one", at=10)
        with self.assertRaisesRegex(ValueError, "precede"):
            admit_evaluation(self.store, "one", resolution={}, at=9)
        with self.assertRaisesRegex(ValueError, "precede"):
            reject_evaluation(self.store, "one", "reason", at=9)

    def test_parallel_same_handle_and_admission_share_one_identity(self):
        with ThreadPoolExecutor(max_workers=6) as executor:
            runs = list(executor.map(lambda _: self.allocate(run_id="parallel", at=1), range(6)))
        self.assertTrue(all(run == runs[0] for run in runs))
        with ThreadPoolExecutor(max_workers=6) as executor:
            admitted = list(executor.map(lambda _: admit_evaluation(self.store, "parallel", resolution={}, at=2), range(6)))
        self.assertTrue(all(run == admitted[0] for run in admitted))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_actors").fetchone()[0], 1)

    def test_evidence_json_checks_identity_and_canonical_encoding(self):
        with database(self.store) as db, transaction(db):
            ref = put_json(db, {"value": [None, 3]})
            self.assertEqual(read_json(db, ref), {"value": [None, 3]})
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b'{"value":[0,3]}', ref))
            with self.assertRaisesRegex(ValueError, "digest"):
                read_json(db, ref)
        with database(self.store) as db, transaction(db):
            for value in ({"number": float("nan")}, {1: "key"}, {"items": (1, 2)}):
                with self.assertRaises(ValueError):
                    put_json(db, value)

    def candidate_fixture(self, *, program=False, participant="direct"):
        interface = register_definition(self.store, document("EnvironmentInterface", {
            "operations": {"set": {"arguments_schema": {"type": "number"}, "result_schema": True,
                                   "call_mode": "proactive"}}, "events": {},
        }), artifact_id="interface")["ref"]
        projection = {"sources": {}, "project": self.function, "schema": True}
        task = register_definition(self.store, document("Task", {
            "environment_interface": interface, "parameters": {"type": "null"},
            "context": projection, "decisions": {"x": {
                "operations": ["set"], "arguments_scope": self.function, "value_schema": {"type": "number"},
                "call_mode": "proactive", "observe": projection,
            }},
            "score": {"sources": {}, "compute": self.function, "schema": True,
                      "interpretation": {"objectives": {}, "constraints": []}},
        }), artifact_id="task")["ref"]
        entry = dict(self.function, options_schema={"type": "null"})
        binding = ({"kind": "program", "decisions": ["x"], "program": entry, "options": None}
                   if program else {"kind": "value", "decision": "x", "value": 1,
                                    "invoke": {"when": "on_start", "operation": "set"}})
        candidate = register_definition(self.store, document("Candidate", {
            "implementations": [{"task": task, "bindings": {"with/~slash": binding}}],
        }), artifact_id="candidate")["ref"]
        evaluation = json.loads(json.dumps(self.document))
        evaluation["spec"]["participants"] = {participant: candidate}
        evaluation = register_definition(self.store, evaluation, artifact_id="with-candidate")["ref"]
        runtime = (document("RuntimeSettings", {
            "backends": {"local": {"adapter": entry, "config": None, "credentials": {}}},
            "participants": {participant: {"candidate": "local"}},
        }) if program else self.runtime)
        allocate_evaluation(self.store, evaluation, runtime, run_id="with-candidate", at=1)
        admit_evaluation(self.store, "with-candidate", resolution={}, at=2)
        return candidate, task

    def test_value_binding_actor_created_at_candidate_admission_and_reused(self):
        candidate, task = self.candidate_fixture()
        saved = admit_candidate(self.store, "with-candidate", "direct", candidate, task,
                                candidate_run_id="candidate-run", at=3)
        self.assertEqual(saved, admit_candidate(self.store, "with-candidate", "direct", candidate, task,
                                               candidate_run_id="candidate-run", at=30))
        self.assertEqual(saved, read_candidate_run(self.store, "candidate-run"))
        actor = read_actor(self.store, saved["bindings"]["with/~slash"])
        self.assertEqual(actor["managed"], 1)
        self.assertEqual(actor["admitted_at"], 3)
        self.assertEqual(actor["definition_pointer"], "/spec/implementations/0/bindings/with~1~0slash")
        self.assertIsNone(actor["measurement_id"])
        self.assertIsNone(actor["state"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)
        other = admit_candidate(self.store, "with-candidate", "direct", candidate, task, at=4)
        self.assertNotEqual(other["bindings"], saved["bindings"])

    def test_candidate_identity_ownership_and_resolution_are_fixed(self):
        candidate, task = self.candidate_fixture(program=True)
        with self.assertRaisesRegex(ValueError, "resolution for each ProgramBinding"):
            admit_candidate(self.store, "with-candidate", "direct", candidate, task, candidate_run_id="program")
        saved = admit_candidate(self.store, "with-candidate", "direct", candidate, task,
                                resolutions={"with/~slash": {"runtime": "fixed"}}, candidate_run_id="program", at=3)
        with self.assertRaises(IdentityConflict):
            admit_candidate(self.store, "with-candidate", "direct", candidate, task,
                            resolutions={"with/~slash": {"runtime": "changed"}}, candidate_run_id="program", at=4)
        with self.assertRaises(IdentityConflict):
            admit_candidate(self.store, "with-candidate", "other", candidate, task,
                            resolutions={"with/~slash": {"runtime": "fixed"}}, candidate_run_id="program", at=4)
        actor = read_actor(self.store, saved["bindings"]["with/~slash"])
        self.assertEqual(actor["managed"], 0)
        self.assertEqual(actor["resolution"], {"runtime": "fixed"})
        with self.assertRaisesRegex(ValueError, "registered Candidate"):
            admit_candidate(self.store, "with-candidate", "direct", self.version, task, at=4)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_candidate_runs").fetchone()[0], 1)

    def test_empty_authored_participant_name_is_preserved(self):
        candidate, task = self.candidate_fixture(participant="")
        saved = admit_candidate(self.store, "with-candidate", "", candidate, task, candidate_run_id="empty", at=3)
        self.assertEqual(saved["participant"], "")
        self.assertEqual(read_actor(self.store, saved["bindings"]["with/~slash"])["participant"], "")

    def test_candidate_retry_changed_unknown_owner_retains_conflict_evidence(self):
        candidate, task = self.candidate_fixture()
        saved = admit_candidate(self.store, "with-candidate", "direct", candidate, task, candidate_run_id="fixed", at=3)
        with self.assertRaises(IdentityConflict) as caught:
            admit_candidate(self.store, "unknown-evaluation", "direct", candidate, task, candidate_run_id="fixed", at=4)
        self.assertEqual(read_candidate_run(self.store, "fixed"), saved)
        with database(self.store) as db:
            issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (caught.exception.issue_id,)).fetchone()
            self.assertEqual(issue["evaluation_run_id"], "with-candidate")
            self.assertEqual(read_json(db, issue["evidence_blob"])["attempted"]["evaluation_run_id"], "unknown-evaluation")

    def execution_fixture(self, *, actor="procedure", identity="execution"):
        return prepare_execution(self.store, submission_id=identity,
            backend_binding={"adapter": dict(self.function, options_schema=True), "config": None, "credentials": {}},
            backend_description={"backend_id": "backend", "config_schema": True, "input_schema": True,
                                 "request_schema": True, "result_schema": True, "tools": {}, "meters": {}},
            input=None, prepared={"ready": True, "issues": [], "request": None, "versions": [], "estimates": {}},
            links=[{"kind": "program_run", "id": actor}, {"kind": "evaluation_run", "id": "run"}],
            execution_id=identity, at=3)

    def test_program_state_requires_linked_execution_and_keeps_terminal_facts(self):
        self.allocate(run_id="run", at=1)
        admitted = admit_evaluation(self.store, "run", resolution={}, procedure_run_id="procedure", at=2)
        self.assertEqual(admitted["report_revision"], 1)
        self.execution_fixture()
        update_execution(self.store, "execution", state={"status": "running", "uncertainty": False, "native": None}, at=4)
        program = {"status": "running", "uncertainty": False, "execution_ids": ["execution"], "candidates": None}
        running = record_actor_state(self.store, "procedure", program, at=5)
        self.assertIsNone(running["activity_ended_at"])
        with self.assertRaisesRegex(ValueError, "matching observed"):
            record_actor_state(self.store, "procedure", dict(program, status="succeeded"), at=6)
        update_execution(self.store, "execution", state={"status": "succeeded", "uncertainty": False, "native": {"code": 0}}, at=7)
        finished = record_actor_state(self.store, "procedure", dict(program, status="succeeded"), at=8)
        self.assertEqual(finished["activity_ended_at"], 8)
        self.assertEqual(record_actor_state(self.store, "procedure", dict(program, status="succeeded"), at=100), finished)
        with self.assertRaises(IdentityConflict):
            record_actor_state(self.store, "procedure", dict(program, status="failed"), at=9)
        self.assertEqual(read_actor(self.store, "procedure"), finished)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements").fetchone()[0], 0)

    def test_program_state_checks_owner_final_list_and_observation_time(self):
        self.allocate(run_id="run", at=1)
        self.allocate(run_id="other", at=1)
        admit_evaluation(self.store, "run", resolution={}, procedure_run_id="procedure", at=2)
        admit_evaluation(self.store, "other", resolution={}, procedure_run_id="other-procedure", at=2)
        self.execution_fixture()
        state = {"status": "submitted", "uncertainty": True, "execution_ids": ["execution"], "candidates": None}
        with self.assertRaisesRegex(ValueError, "explicitly link"):
            record_actor_state(self.store, "other-procedure", state, at=4)
        with self.assertRaisesRegex(ValueError, "final list"):
            record_actor_state(self.store, "procedure", dict(state, candidates=[]), at=4)
        with self.assertRaisesRegex(ValueError, "precedes"):
            record_actor_state(self.store, "procedure", state, at=2.5)
        self.assertIsNone(read_actor(self.store, "procedure")["state"])

    def test_program_end_requires_all_linked_executions_to_be_confirmed_terminal(self):
        self.allocate(run_id="run", at=1)
        admit_evaluation(self.store, "run", resolution={}, procedure_run_id="procedure", at=2)
        self.execution_fixture(identity="one")
        self.execution_fixture(identity="two")
        update_execution(self.store, "one", state={"status": "succeeded", "uncertainty": False, "native": None}, at=4)
        update_execution(self.store, "two", state={"status": "running", "uncertainty": False, "native": None}, at=4)
        state = {"status": "succeeded", "uncertainty": False, "execution_ids": ["one", "two"], "candidates": None}
        record_actor_state(self.store, "procedure", dict(state, status="running"), at=4.5)
        with self.assertRaisesRegex(ValueError, "still active"):
            record_actor_state(self.store, "procedure", state, at=5)
        with self.assertRaisesRegex(ValueError, "cannot remove"):
            record_actor_state(self.store, "procedure", dict(state, execution_ids=["one"]), at=5)
        update_execution(self.store, "two", state={"status": "cancelled", "uncertainty": False, "native": None}, at=5)
        update_execution(self.store, "two", state={"status": "cancelled", "uncertainty": True, "native": None}, at=6)
        with self.assertRaisesRegex(ValueError, "remains uncertain"):
            record_actor_state(self.store, "procedure", state, at=7)
        update_execution(self.store, "two", state={"status": "cancelled", "uncertainty": False, "native": None}, at=8)
        self.assertEqual(record_actor_state(self.store, "procedure", state, at=9)["activity_ended_at"], 9)

    def test_related_physical_execution_does_not_extend_program_lifetime(self):
        self.allocate(run_id="run", at=1)
        admit_evaluation(self.store, "run", resolution={}, procedure_run_id="procedure", at=2)
        self.execution_fixture(identity="program")
        self.execution_fixture(identity="physical-work")
        update_execution(self.store, "program", state={"status": "succeeded", "uncertainty": False, "native": None}, at=4)
        update_execution(self.store, "physical-work", state={"status": "running", "uncertainty": False, "native": None}, at=4)
        actor = record_actor_state(self.store, "procedure", {
            "status": "succeeded", "uncertainty": False, "execution_ids": ["program"], "candidates": None,
        }, at=5)
        self.assertEqual(actor["activity_ended_at"], 5)
        with database(self.store) as db:
            physical = json.loads(db.execute("SELECT state_json FROM evaluation_executions WHERE execution_id='physical-work'").fetchone()[0])
            self.assertEqual(physical["status"], "running")


if __name__ == "__main__":
    unittest.main()
