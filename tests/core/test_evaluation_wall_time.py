"""Wall-time limits use durable Evaluation and participant admissions."""

from copy import deepcopy
from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._evaluation_executions import prepare_execution, update_execution
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_wall_time import (
    WallTimeAdmissionRejected, WallTimeStartPending, _applied_wall_time_limits, applied_wall_time_limits,
    read_wall_time, read_wall_time_program_ends, record_wall_time_program_end, require_wall_time_admission,
)
from optpilot._experiment_store import database, transaction
from optpilot.candidate_runtime import CandidateDockerBackend, freeze_generator_sdk
from optpilot.definition_store import read_definition, register_definition
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, reject_evaluation

import test_evaluation_ledger as fixture


def limit(duration, enforcement, *, participant=None, meter="wall_time_seconds"):
    result = {"meter": meter, "limit": duration, "enforcement": enforcement}
    if participant is not None:
        result["participant"] = participant
    return result


class EvaluationWallTimeTests(unittest.TestCase):
    def setUp(self):
        self.setup_definitions()

    def setup_definitions(self):
        fixture.EvaluationLedgerTest.setUp(self)
        self.candidate, self.task = fixture.EvaluationLedgerTest.candidate_fixture(self)
        program = {**self.function, "options_schema": {"type": "null"}}
        self.generator = self.save("search", fixture.document("CandidateGenerator", {"program": program, "options": None}))
        self.evaluation = deepcopy(self.document)
        self.evaluation["spec"]["participants"] = {"direct": self.candidate, "search": self.generator}
        self.settings = fixture.document("RuntimeSettings", {
            "backends": {"local": {"adapter": program, "config": None, "credentials": {}}},
            "participants": {"search": {"generator": "local"}},
        })

    def save(self, identity, document):
        return register_definition(self.store, document, artifact_id=identity)["ref"]

    def allocate(self, *limits):
        self.evaluation["spec"]["budget"]["limits"] = list(limits)
        version = self.save("wall-time-evaluation", self.evaluation)
        return allocate_evaluation(self.store, version, self.settings, run_id="wall-time", at=100)["id"]

    def generator_admission(self, run_id, actor_id, at, *, ended_at=None):
        with database(self.store) as db, transaction(db):
            db.execute(
                """INSERT INTO evaluation_actors
                       (run_id,evaluation_run_id,role,managed,participant,definition_version,definition_pointer,
                        options_json,resolution_json,admitted_at,activity_ended_at)
                   VALUES (?,?,'generator',0,'search',?,'/spec/program','null','{}',?,?)""",
                (actor_id, run_id, self.generator, at, ended_at),
            )

    def guardian_execution(self, run_id, actor_id):
        image = "sha256:" + "1" * 64
        backend = CandidateDockerBackend(self.root / "wall-time-provider", resource_store=self.store, image_id=image)
        program = read_definition(self.store, self.generator)["document"]["spec"]["program"]
        value = {"program": program, "sdk": freeze_generator_sdk(self.store), "resources": [],
                 "start": {"message_id": "start", "sequence": 1, "payload": {
                     "type": "program_started", "program_run_id": actor_id, "role": "generator",
                     "options": None, "instances": [],
                 }}}
        with patch.object(backend, "_connect"):
            prepared = backend.prepare(value, [])
        execution = prepare_execution(self.store, submission_id=f"generator-program:{actor_id}",
            backend_binding=backend.binding(self.store), backend_description=backend.describe(), input=value, prepared=prepared,
            links=[{"kind": "evaluation_run", "id": run_id}, {"kind": "program_run", "id": actor_id}], at=125)
        state = {"status": "succeeded", "uncertainty": False, "backend_execution_id": "native-" + actor_id,
                 "native": {"image_id": image, "guardian": {"status": "succeeded", "uncertainty": False,
                     "sandbox_empty": True, "started_at": 131, "ended_at": 147, "result": {"exit_code": 0}}}}
        return execution["execution_id"], state

    def test_allocation_rejection_and_proposed_start_are_distinct(self):
        run_id = self.allocate(limit(60, "hard"))
        self.assertIsNone(read_wall_time(self.store, run_id)["started_at"])
        self.assertEqual(read_wall_time(self.store, run_id)["deadlines"], {"hard": None})
        with self.assertRaises(WallTimeStartPending):
            applied_wall_time_limits(self.store, run_id)
        with database(self.store) as db, transaction(db):
            self.assertEqual(_applied_wall_time_limits(db, run_id, pending_start_at=105), [
                {"meter": "wall_time_seconds", "enforcement": "hard", "deadline": 165},
            ])
        self.assertIsNone(read_wall_time(self.store, run_id)["started_at"])
        reject_evaluation(self.store, run_id, "before admission", at=108)
        with database(self.store) as db, transaction(db), self.assertRaises(WallTimeStartPending):
            _applied_wall_time_limits(db, run_id, pending_start_at=110)
        self.assertEqual(read_wall_time(self.store, run_id)["deadlines"], {"hard": None})

    def test_fixed_candidate_and_generator_anchors_survive_queue_idle_and_restart(self):
        run_id = self.allocate(limit(100, "hard"), limit(30, "hard", participant="direct"),
                               limit(50, "admission", participant="search"))
        admit_evaluation(self.store, run_id, resolution={}, at=110)
        self.assertEqual(read_wall_time(self.store, run_id)["started_at"], 110)
        self.assertEqual(read_wall_time(self.store, run_id, participant="search")["deadlines"], {"admission": None})
        with database(self.store) as db, transaction(db):
            self.assertEqual(_applied_wall_time_limits(db, run_id, participants=["direct"], pending_start_at=130)[0]["deadline"], 160)
        admit_candidate(self.store, run_id, "direct", self.candidate, self.task, candidate_run_id="managed", at=130)
        self.generator_admission(run_id, "generator-one", 140, ended_at=145)
        self.generator_admission(run_id, "generator-two", 152)
        self.generator_admission(run_id, "clock-moved-back", 132)
        admit_candidate(self.store, run_id, "direct", self.candidate, self.task, candidate_run_id="again", at=185)
        admit_candidate(self.store, run_id, "direct", self.candidate, self.task, candidate_run_id="backdated", at=129)
        result = read_wall_time(self.store, run_id, participant="search")
        self.assertEqual((result["started_at"], result["deadlines"]), (140, {"admission": 190}))
        self.assertEqual(read_wall_time(self.store, run_id, participant="direct")["deadlines"], {"hard": 160})
        self.assertEqual(read_wall_time(self.store, run_id)["deadlines"], {"hard": 210})
        with database(self.store) as db, transaction(db):
            self.assertEqual(_applied_wall_time_limits(db, run_id, participants=["direct"], pending_start_at=199)[0]["deadline"], 160)

    def test_shared_work_uses_earliest_deadline_per_enforcement(self):
        run_id = self.allocate(limit(90, "hard"), limit(25, "admission"), limit(80, "hard", participant="direct"),
                               limit(20, "admission", participant="direct"), limit(50, "hard", participant="search"),
                               limit(12, "admission", participant="search"), limit(0, "hard", meter="trial_count"))
        admit_evaluation(self.store, run_id, resolution={}, at=110)
        admit_candidate(self.store, run_id, "direct", self.candidate, self.task, candidate_run_id="managed", at=120)
        self.generator_admission(run_id, "search-run", 118)
        self.assertEqual(applied_wall_time_limits(self.store, run_id, participants=["direct", "search"]), [
            {"meter": "wall_time_seconds", "enforcement": "hard", "deadline": 168},
            {"meter": "wall_time_seconds", "enforcement": "admission", "deadline": 130},
        ])
        self.assertEqual(applied_wall_time_limits(self.store, run_id, participants=["direct"]), [
            {"meter": "wall_time_seconds", "enforcement": "hard", "deadline": 200},
            {"meter": "wall_time_seconds", "enforcement": "admission", "deadline": 135},
        ])
        with self.assertRaisesRegex(ValueError, "declared"):
            applied_wall_time_limits(self.store, run_id, participants=["unknown"])

    def test_admission_uses_fresh_timestamp_and_estimate_while_hard_requires_time_left(self):
        run_id = self.allocate(limit(40, "hard"), limit(30, "admission"))
        admit_evaluation(self.store, run_id, resolution={}, at=110)
        applied = applied_wall_time_limits(self.store, run_id)
        require_wall_time_admission(applied, at=131, estimated_seconds=9)
        with self.assertRaisesRegex(WallTimeAdmissionRejected, "estimated duration"):
            require_wall_time_admission(applied, at=132, estimated_seconds=9)
        with self.assertRaisesRegex(WallTimeAdmissionRejected, "requires a duration estimate"):
            require_wall_time_admission(applied, at=117)
        with self.assertRaisesRegex(WallTimeAdmissionRejected, "hard wall-time deadline"):
            require_wall_time_admission(applied, at=150, estimated_seconds=0)
        with self.assertRaises(ValueError):
            require_wall_time_admission(applied, at=117, estimated_seconds=True)

    def test_inactivity_and_seal_observations_have_their_own_clock_facts(self):
        run_id = self.allocate(limit(10, "hard"))
        admit_evaluation(self.store, run_id, resolution={}, at=110)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET activity_ended_at=170,sealed_at=190 WHERE id=?", (run_id,))
        self.assertEqual(read_wall_time(self.store, run_id), {
            "evaluation_run_id": run_id, "participant": None, "started_at": 110, "deadlines": {"hard": 120},
            "evaluation_inactive_observed_at": 170, "evaluation_sealed_at": 190,
        })

    @unittest.skipUnless(os.name == "posix", "Candidate Docker provider requires POSIX.")
    def test_program_ends_keep_actual_time_distinct_from_delayed_confirmation(self):
        run_id = self.allocate(limit(60, "hard", participant="search"))
        admit_evaluation(self.store, run_id, resolution={}, at=110)
        self.generator_admission(run_id, "first", 123)
        execution_id, state = self.guardian_execution(run_id, "first")
        update_execution(self.store, execution_id, state=state, at=184)
        self.assertEqual(read_wall_time_program_ends(self.store, run_id), [])
        observed = record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=190)
        self.assertEqual((observed["actual_ended_at"], observed["confirmed_at"]), (147, 190))
        self.assertEqual(observed["participant"], "search")
        self.assertEqual(observed["evidence"]["backend_execution_id"], "native-first")
        update_execution(self.store, execution_id, at=210)
        self.assertEqual(record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=230), observed)
        self.assertEqual(read_wall_time_program_ends(self.store, run_id), [observed])
        self.assertEqual(read_wall_time_program_ends(self.store, run_id, participant="search"), [observed])
        self.assertEqual(read_wall_time_program_ends(self.store, run_id, participant="direct"), [])
        another = allocate_evaluation(self.store, self.save("separate", self.evaluation), self.settings,
                                      run_id="another", at=100)["id"]
        admit_evaluation(self.store, another, resolution={}, at=110)
        self.assertEqual(read_wall_time_program_ends(self.store, another), [])
        with self.assertRaisesRegex(ValueError, "in this Evaluation"):
            record_wall_time_program_end(self.store, another, execution_id, confirmed_at=231)
        state["native"]["guardian"]["ended_at"] = 148
        update_execution(self.store, execution_id, state=state, at=231)
        with self.assertRaisesRegex(IdentityConflict, "different actual evidence"):
            record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=232)
        self.assertEqual(read_wall_time_program_ends(self.store, run_id), [observed])

    @unittest.skipUnless(os.name == "posix", "Candidate Docker provider requires POSIX.")
    def test_legacy_observations_require_positive_native_cleanup_evidence(self):
        with patch("optpilot._experiment_store.EXPERIMENT_SCHEMA",
                   replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:14])):
            self.setup_definitions()
            run_id = self.allocate(limit(10, "hard"))
            admit_evaluation(self.store, run_id, resolution={}, at=110)
            self.generator_admission(run_id, "legacy-generator", 123, ended_at=175)
            execution_id, state = self.guardian_execution(run_id, "legacy-generator")
            update_execution(self.store, execution_id, state={**state, "native": None}, at=180)
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_runs SET activity_ended_at=185,sealed_at=196 WHERE id=?", (run_id,))
        self.assertEqual(read_wall_time_program_ends(self.store, run_id), [])
        with self.assertRaisesRegex(ValueError, "no confirmed program end"):
            record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=200)
        missing_cleanup = {**state, "native": {**state["native"],
            "guardian": {**state["native"]["guardian"], "sandbox_empty": False}}}
        update_execution(self.store, execution_id, state=missing_cleanup, at=201)
        with self.assertRaisesRegex(ValueError, "no confirmed program end"):
            record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=202)
        update_execution(self.store, execution_id, state=state, at=203)
        with self.assertRaisesRegex(ValueError, "actual end <= confirmation"):
            record_wall_time_program_end(self.store, run_id, execution_id, confirmed_at=146)
        self.assertEqual(read_wall_time_program_ends(self.store, run_id), [])

    def test_legacy_backfill_uses_earliest_recorded_timestamp_and_never_rewrites_it(self):
        # Use a separate version 11 store until the first wall-time read.
        with patch("optpilot._experiment_store.EXPERIMENT_SCHEMA",
                   replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:11])):
            self.setup_definitions()
            run_id = self.allocate(limit(60, "hard", participant="search"))
            admit_evaluation(self.store, run_id, resolution={}, at=110)
            self.generator_admission(run_id, "legacy-a", 140)
            self.generator_admission(run_id, "legacy-b", 130)
            admit_candidate(self.store, run_id, "direct", self.candidate, self.task, candidate_run_id="legacy-direct", at=127)
        self.assertEqual(read_wall_time(self.store, run_id, participant="search")["deadlines"], {"hard": 190})
        self.assertEqual(read_wall_time(self.store, run_id, participant="direct")["started_at"], 127)
        self.generator_admission(run_id, "new-admission", 125)
        self.assertEqual(read_wall_time(self.store, run_id, participant="search")["started_at"], 130)
