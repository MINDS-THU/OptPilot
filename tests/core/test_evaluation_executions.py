"""Execution identity, backend evidence and global usage without executing work."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import _evaluation_executions as executions
from optpilot._evaluation_executions import (
    add_execution_links, prepare_execution, read_execution, record_execution_use, record_preparation, record_usage, update_execution,
)
from optpilot._evaluation_requests import accept_request, lookup_request, save_request_progress
from optpilot._execution_use_runtime import observe_execution_use
from optpilot._evaluation_store import IdentityConflict, put_json, read_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation


class EvaluationExecutionsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "declaration.txt").write_text("No code or backend is executed by these tests.\n")
        self.directory = freeze_directory(self.store, source)
        self.program = {"source": self.directory, "command": ["never-run"], "options_schema": {"type": "null"}}
        self.binding = {"adapter": self.program, "config": {"endpoint": "test"}, "credentials": {"token": "vault/test"}}
        self.description = {
            "backend_id": "backend-one", "config_schema": {"type": "object"}, "input_schema": {"type": "object"},
            "request_schema": {"type": "object"}, "result_schema": {"type": ["object", "null"]}, "tools": {},
            "meters": {"tokens": {"unit": "token", "enforcement": ["admission"]}},
        }
        self.prepared = {"ready": True, "issues": [], "request": {"native": "request"},
                         "estimates": {"tokens": 3}, "versions": ["code/sha256:123", "flow/v4"]}
        self.evaluation = register_definition(self.store, self.document("Evaluation", {
            "instances": [], "participants": {}, "assignments": [], "procedure": self.program,
            "procedure_options": None, "environments": {}, "permissions": {"source": self.directory, "command": ["never-run"]},
            "trials": {}, "budget": {"limits": []}, "report": {},
        }), artifact_id="evaluation")["ref"]
        self.actors = {}
        for owner in ("run-a", "run-b"):
            allocate_evaluation(self.store, self.evaluation,
                                self.document("RuntimeSettings", {"backends": {}, "participants": {}}), run_id=owner, at=1)
            self.actors[owner] = admit_evaluation(self.store, owner, resolution={}, at=2)["procedure_run_id"]
        self.counter = 0

    @staticmethod
    def document(kind, spec):
        return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}

    def cause(self, owner="run-a"):
        self.counter += 1
        return accept_request(
            self.store, channel="service", scope_id=self.actors[owner], actor_run_id=self.actors[owner],
            request_id=f"request-{self.counter}", method="use_tool", params={"name": "test"}, at=3,
        )["journal_id"]

    def ready(self, **changes):
        values = dict(submission_id="submission", backend_binding=deepcopy(self.binding),
                      backend_description=deepcopy(self.description), input={"input": 7},
                      prepared=deepcopy(self.prepared), links=[{"kind": "evaluation_run", "id": "run-a"}], at=4)
        values.update(changes)
        return prepare_execution(self.store, **values)

    def usage(self, identity="cost", amount=1, records=None):
        return {"cost_id": identity, "meter": "tokens", "amount": amount, "record_ids": records or []}

    def result(self, status="pending", usage=None, **extra):
        return {"status": status, "usage": usage or [], "issues": [], **extra}

    def state(self, status, *, uncertainty=False, native=None, **extra):
        return {"status": status, "uncertainty": uncertainty, "native": native, **extra}

    def counts(self):
        with database(self.store) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("evaluation_executions", "evaluation_usage", "blobs"))

    def test_ready_submission_is_fixed_idempotent_and_does_not_claim_acceptance(self):
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(lambda _: self.ready(), range(2)))
        self.assertEqual(rows[0], rows[1])
        value = rows[0]
        self.assertEqual(value["state"], self.state("submitted", uncertainty=True))
        self.assertEqual(value["result"], self.result())
        self.assertIsNone(value["backend_execution_id"])
        self.assertEqual(value["request"], self.prepared["request"])
        self.assertEqual(value["versions"], self.prepared["versions"])
        self.assertEqual(value["backend_binding"]["credentials"], {"token": "vault/test"})
        self.assertEqual(self.counts()[0], 1)
        self.assertEqual(self.ready(at=50), value)

    def test_preparation_attempts_are_journal_only_and_write_once(self):
        journal = self.cause()
        pending = {"ready": False, "issues": ["Not ready"], "estimates": {}, "versions": []}
        saved = record_preparation(self.store, journal, step_key="prepare-1", prepared=pending)
        self.assertEqual(record_preparation(self.store, journal, step_key="prepare-1", prepared=pending), saved)
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.ready(prepared=pending, cause_journal_id=journal)
        self.assertEqual(self.counts()[0], 0)
        with self.assertRaises(IdentityConflict) as conflict:
            record_preparation(self.store, journal, step_key="prepare-1", prepared=self.prepared)
        self.assertIsNotNone(conflict.exception.issue_id)
        self.assertEqual(lookup_request(self.store, journal)["progress"]["execution_preparations"]["prepare-1"], pending)
        record_preparation(self.store, journal, step_key="prepare-2", prepared=self.prepared)
        kept = save_request_progress(self.store, journal, {"other": "work"})
        self.assertEqual(len(kept["progress"]["execution_preparations"]), 2)
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, journal, {"execution_preparations": {}})

    def test_same_submission_rejects_changed_fixed_content_and_execution_id(self):
        first = self.ready()
        description = {**self.description, "result_schema": True}
        binding = {**self.binding, "config": {"endpoint": "changed"}}
        for changes in (
            {"input": {"changed": 1}}, {"prepared": {**self.prepared, "request": {"different": 1}}},
            {"prepared": {**self.prepared, "versions": ["new/version"]}}, {"backend_binding": binding},
            {"backend_description": description}, {"execution_id": "another-id"},
            {"links": [{"kind": "evaluation_run", "id": "run-b"}]}, {"cause_journal_id": self.cause()},
            {"cause_journal_id": "unknown-replacement-cause"},
        ):
            with self.subTest(changes=changes), self.assertRaises(IdentityConflict) as conflict:
                self.ready(**changes)
            self.assertIsNotNone(conflict.exception.issue_id)
            with database(self.store) as db:
                owner = db.execute("SELECT evaluation_run_id FROM evaluation_evidence_issues WHERE issue_id=?",
                                   (conflict.exception.issue_id,)).fetchone()[0]
                self.assertEqual(owner, "run-a")
            self.assertEqual(read_execution(self.store, first["execution_id"])["request"], self.prepared["request"])
        with self.assertRaises(IdentityConflict):
            self.ready(submission_id="another", execution_id=first["execution_id"])
        self.assertEqual(self.counts()[0], 1)

    def test_submission_scope_and_nonunique_native_execution_ids(self):
        first = self.ready()
        second = self.ready(submission_id="second", links=[{"kind": "evaluation_run", "id": "run-b"}])
        other = self.ready(backend_description={**self.description, "backend_id": "backend-two"})
        for value in (first, second, other):
            update_execution(self.store, value["execution_id"], state=self.state("accepted", backend_execution_id="native"), at=5)
        self.assertEqual(read_execution(self.store, first["execution_id"])["related_execution_ids"], [second["execution_id"]])
        self.assertEqual(read_execution(self.store, other["execution_id"])["related_execution_ids"], [])
        with self.assertRaises(IdentityConflict):
            update_execution(self.store, first["execution_id"], state=self.state("running", backend_execution_id="changed"), at=6)

    def test_uncertainty_keeps_confirmed_state_and_terminal_result_is_independent(self):
        identity = self.ready()["execution_id"]
        update_execution(self.store, identity, state=self.state("running", backend_execution_id="native"), at=5)
        uncertain = update_execution(self.store, identity, state=self.state("running", uncertainty=True, native="disconnected"), at=6)
        self.assertEqual(uncertain["state"]["status"], "running")
        self.assertEqual(uncertain["state"]["backend_execution_id"], "native")
        with self.assertRaisesRegex(ValueError, "last confirmed"):
            update_execution(self.store, identity, state=self.state("failed", uncertainty=True), at=7)
        done = update_execution(self.store, identity, state=self.state("succeeded", native={"cleanup": "pending"}), at=8)
        self.assertEqual(done["result"]["status"], "pending")
        late = update_execution(self.store, identity, state=self.state("queued"), at=9)
        self.assertEqual(late["state"], done["state"])
        cleaned = update_execution(self.store, identity, state=self.state("succeeded", native={"cleanup": "done"}), at=10)
        self.assertEqual(cleaned["state"]["native"], {"cleanup": "done"})
        with self.assertRaises(IdentityConflict):
            update_execution(self.store, identity, state=self.state("failed"), at=11)
        self.assertEqual(read_execution(self.store, identity)["state"], cleaned["state"])

    def test_result_recovery_preserves_acquired_data_and_usage_without_changing_execution(self):
        identity = self.ready()["execution_id"]
        partial = update_execution(self.store, identity, state=self.state("failed"),
                                   result=self.result("incomplete", value="raw partial data"), at=5)
        self.assertEqual(partial["result"]["value"], "raw partial data")
        unavailable = update_execution(self.store, identity, result=self.result("unavailable"), at=6)
        self.assertEqual(unavailable["result"]["status"], "incomplete")
        available = update_execution(self.store, identity,
                                     result=self.result("available", value={"score": 0}, usage=[self.usage()]), at=7)
        self.assertEqual(available["state"]["status"], "failed")
        later = update_execution(self.store, identity, result=self.result("pending"), at=8)
        self.assertEqual(later["result"]["value"], {"score": 0})
        self.assertEqual(later["result"]["usage"], [self.usage()])
        with self.assertRaises(IdentityConflict):
            update_execution(self.store, identity, result=self.result("available", value={"score": 1}), at=9)
        other = self.ready(submission_id="unavailable")["execution_id"]
        update_execution(self.store, other, result=self.result("unavailable"), at=5)
        recovered = update_execution(self.store, other, result=self.result("available", value=None), at=6)
        self.assertEqual(recovered["result"]["status"], "available")
        self.assertIn("value", recovered["result"])

    def test_global_cost_identity_is_counted_once_across_evaluations(self):
        first = self.ready()["execution_id"]
        second = self.ready(submission_id="shared", links=[{"kind": "evaluation_run", "id": "run-b"}])["execution_id"]
        for identity in (first, second, first):
            record_usage(self.store, identity, self.usage(), at=5)
        self.assertEqual(self.counts()[1], 1)
        for identity in (first, second):
            self.assertEqual(read_execution(self.store, identity)["result"]["usage"], [self.usage()])
        with database(self.store) as db:
            row = db.execute("SELECT first_reporting_execution_id,recorded_at FROM evaluation_usage").fetchone()
            self.assertEqual(tuple(row), (first, 5))
        record_usage(self.store, second, self.usage("same-amount-different-cost"), at=6)
        self.assertEqual(self.counts()[1], 2)

    def test_available_output_and_later_usage_do_not_invent_backend_acceptance_or_completion(self):
        identity = self.ready()["execution_id"]
        observed = update_execution(self.store, identity, result=self.result("available", value={"data": 0}), at=5)
        self.assertIsNone(observed["backend_execution_id"])
        self.assertEqual(observed["state"], self.state("submitted", uncertainty=True))
        later = record_usage(self.store, identity, self.usage("late-cost"), at=6)
        self.assertEqual(later["result"]["value"], {"data": 0})
        self.assertEqual(later["result"]["usage"], [self.usage("late-cost")])
        self.assertEqual(later["state"], observed["state"])
        accepted = update_execution(self.store, identity, state=self.state("accepted", backend_execution_id="found"), at=7)
        self.assertEqual(accepted["result"], later["result"])
        self.assertEqual(accepted["state"]["status"], "accepted")

    def test_known_measurement_call_and_raw_record_links_use_the_actual_owner(self):
        import test_evaluation_measurements as measurements_fixture

        fixture = measurements_fixture.EvaluationMeasurementTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        measurement = fixture.admit()
        fixture.fixture.stream()
        journal = fixture.fixture.poll([measurements_fixture.records_fixture.message()], position=1,
                                       run=fixture.run)
        record = fixture.fixture.ingest(journal)["record_ids"][0]
        assignment = measurement["assignments"][0]
        # This rejected call is a structural fixture for execution linkage;
        # operation submission and permissions are not exercised by this test.
        with database(fixture.store) as db, transaction(db):
            submission = put_json(db, {"value": 2})
            db.execute("""INSERT INTO evaluation_calls
                (call_id,actor_run_id,submission_id,submission_blob,submission_digest,measurement_id,
                 assignment_id,assignment_revision,operation,principal_json,state_json,created_at,updated_at)
                VALUES ('call',?,'call-submission',?,'fixture',?,?,0,'work','{}','{}',6,6)""",
                       (assignment["actor_run_id"], submission, measurement["measurement_id"], assignment["assignment_id"]))
        binding = {**self.binding, "adapter": fixture.fixture.program}
        links = [{"kind": "measurement", "id": measurement["measurement_id"]}, {"kind": "call", "id": "call"}]
        value = prepare_execution(fixture.store, submission_id="child-execution", backend_binding=binding,
                                  backend_description=self.description, input={}, prepared=self.prepared, links=links, at=8)
        saved = record_usage(fixture.store, value["execution_id"], self.usage(records=[record]), at=9)
        self.assertEqual(saved["result"]["usage"][0]["record_ids"], [record])
        with self.assertRaisesRegex(ValueError, "actual targets"):
            add_execution_links(fixture.store, value["execution_id"], [{"kind": "evaluation_run", "id": "run"}], at=10)
        self.assertEqual(read_execution(fixture.store, value["execution_id"])["links"], links)

    def test_usage_conflict_rolls_back_whole_observation_but_preserves_conflict_evidence(self):
        first = self.ready()["execution_id"]
        record_usage(self.store, first, self.usage(), at=5)
        second = self.ready(submission_id="second")["execution_id"]
        before = read_execution(self.store, second)
        with self.assertRaises(IdentityConflict) as conflict:
            update_execution(self.store, second, state=self.state("succeeded"),
                             result=self.result("available", value=None,
                                                usage=[self.usage("new"), self.usage(amount=2)]), at=6)
        self.assertEqual(read_execution(self.store, second), before)
        self.assertEqual(self.counts()[1], 1)
        with database(self.store) as db:
            issue = db.execute("SELECT evidence_blob FROM evaluation_evidence_issues WHERE issue_id=?",
                               (conflict.exception.issue_id,)).fetchone()
            self.assertIn("Cost identity", read_json(db, issue[0])["error"])

    def test_links_derive_actual_owners_allow_explicit_sharing_and_reject_false_claims(self):
        program_a = {"kind": "program_run", "id": self.actors["run-a"]}
        program_b = {"kind": "program_run", "id": self.actors["run-b"]}
        cause = self.cause()
        value = self.ready(links=[program_a], cause_journal_id=cause)
        with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
            self.ready(submission_id="bad-cause", links=[program_b], cause_journal_id=cause)
        with self.assertRaisesRegex(ValueError, "actual targets"):
            self.ready(submission_id="bad-owner", links=[{"kind": "evaluation_run", "id": "run-a"}, program_b])
        shared = add_execution_links(self.store, value["execution_id"], [program_b], at=5)
        self.assertEqual(shared["links"], [program_a, program_b])
        self.assertEqual(self.ready(links=[program_a], cause_journal_id=cause)["execution_id"], value["execution_id"])
        with self.assertRaisesRegex(ValueError, "itself"):
            add_execution_links(self.store, value["execution_id"], [{"kind": "execution", "id": value["execution_id"]}], at=6)
        before = read_execution(self.store, value["execution_id"])
        with self.assertRaisesRegex(ValueError, "Unknown call"):
            add_execution_links(self.store, value["execution_id"], [{"kind": "call", "id": "missing"}], at=6)
        self.assertEqual(read_execution(self.store, value["execution_id"]), before)
        other = self.ready(submission_id="related", links=[{"kind": "execution", "id": value["execution_id"]}])
        self.assertEqual(other["links"][0]["id"], value["execution_id"])

    def test_invalid_preparation_schemas_resources_and_results_are_rejected(self):
        bad_binding = deepcopy(self.binding)
        bad_binding["adapter"]["source"]["ref"] = "directory:sha256:" + "a" * 64
        for changes in (
            {"input": None}, {"prepared": {**self.prepared, "request": None}},
            {"prepared": {**self.prepared, "issues": ["cannot execute"]}},
            {"prepared": {**self.prepared, "estimates": {"tokens": True}}},
            {"prepared": {**self.prepared, "estimates": {"tokens": -1}}},
            {"prepared": {**self.prepared, "estimates": {"not-registered": 1}}},
            {"backend_binding": bad_binding},
            {"backend_description": {**self.description, "input_schema": {"type": "invalid-type"}}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.ready(**changes)
        self.assertEqual(self.counts()[0], 0)
        identity = self.ready()["execution_id"]
        for result in ([], self.result("available"), self.result("available", value="wrong schema"),
                       self.result("pending", value=None), self.result("unavailable", value=None)):
            with self.subTest(result=result), self.assertRaises(ValueError):
                update_execution(self.store, identity, result=result, at=5)

    def test_usage_requires_registered_meter_finite_amount_and_existing_evidence(self):
        identity = self.ready()["execution_id"]
        for usage in (
            self.usage(amount=True), self.usage(amount=-1), self.usage(amount=float("inf")),
            {**self.usage(), "meter": "missing"}, self.usage(records=["missing"]),
            {**self.usage(), "extra": None},
        ):
            with self.subTest(usage=usage), self.assertRaises(ValueError):
                record_usage(self.store, identity, usage, at=5)
        self.assertEqual(self.counts()[1], 0)
        other = self.ready(submission_id="other-unit", backend_description={**self.description, "meters": {
            "tokens": {"unit": "different-unit", "enforcement": []},
        }})["execution_id"]
        record_usage(self.store, identity, self.usage(), at=5)
        with self.assertRaisesRegex(IdentityConflict, "meter units"):
            record_usage(self.store, other, self.usage(), at=5)

    def test_usage_accepts_an_empty_name_when_that_meter_is_declared(self):
        description = {**self.description, "meters": {"": {"unit": "count", "enforcement": []}}}
        value = self.ready(backend_description=description, prepared={**self.prepared, "estimates": {"": 1}})
        usage = {**self.usage(), "meter": ""}
        saved = record_usage(self.store, value["execution_id"], usage, at=5)
        self.assertEqual(saved["result"]["usage"], [usage])
        self.assertEqual(self.counts()[1], 1)

    def test_creation_cannot_precede_cause_but_exact_replay_keeps_original_time(self):
        cause = self.cause()
        with self.assertRaisesRegex(ValueError, "precede.*cause"):
            self.ready(cause_journal_id=cause, at=2)
        self.assertEqual(self.counts()[0], 0)
        original = self.ready(cause_journal_id=cause, at=3)
        self.assertEqual(self.ready(cause_journal_id=cause, at=1), original)

    def test_interrupted_creation_rolls_back_new_blobs_and_execution(self):
        original = executions.put_json
        before = self.counts()
        calls = 0

        def interrupted(db, value):
            nonlocal calls
            calls += 1
            result = original(db, value)
            if calls == 2:
                raise RuntimeError("Interrupted after both immutable blobs")
            return result

        with patch("optpilot._evaluation_executions.put_json", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                self.ready()
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.ready()["request"], self.prepared["request"])

    def test_interrupted_usage_rolls_back_increment_and_result(self):
        identity = self.ready()["execution_id"]
        original = executions._save_usage
        before = read_execution(self.store, identity)

        def interrupted(*args):
            original(*args)
            raise RuntimeError("Interrupted after cost insert")

        with patch("optpilot._evaluation_executions._save_usage", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                record_usage(self.store, identity, self.usage(), at=5)
        self.assertEqual(self.counts()[1], 0)
        self.assertEqual(read_execution(self.store, identity), before)

    def test_saved_native_request_and_versions_are_verified_on_read(self):
        first = self.ready()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"null", first["request_blob"]))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            read_execution(self.store, first["execution_id"])
        other = self.ready(submission_id="other", prepared={**self.prepared, "request": {"new": True}})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_executions SET versions_json=? WHERE execution_id=?",
                       (encode(["forged"]), other["execution_id"]))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            read_execution(self.store, other["execution_id"])

    def use_fixture(self, *, running=False):
        import test_evaluation_measurements as measurements_fixture

        fixture = measurements_fixture.EvaluationMeasurementTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        measurement = fixture.running() if running else fixture.admit()
        execution = prepare_execution(fixture.store, submission_id="used-execution",
            backend_binding={**self.binding, "adapter": fixture.fixture.program}, backend_description=self.description,
            input={"actual": "native input"}, prepared=self.prepared,
            links=[{"kind": "measurement", "id": measurement["measurement_id"]}], at=11 if running else 7)
        return fixture, measurement, execution

    @staticmethod
    def use_boundary(wall_time, position=0, system_time=None):
        return {"position": position, "wall_time": wall_time, "system_time": system_time}

    def test_explicit_execution_use_does_not_infer_backend_or_measurement_activity(self):
        fixture, measurement, execution = self.use_fixture()
        start = self.use_boundary(8)
        original_execution = read_execution(fixture.store, execution["execution_id"])
        saved = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                     start=start, coordinator_id="coordinator", at=9)
        self.assertIsNone(saved["start"])
        self.assertEqual(saved["status"], "preparing")
        self.assertEqual(saved["execution_use"], [{"execution_id": execution["execution_id"], "start": start}])
        self.assertEqual(read_execution(fixture.store, execution["execution_id"]), original_execution)
        self.assertEqual(record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                         start=start, coordinator_id="coordinator", at=0), saved)
        end = self.use_boundary(10)
        finished = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                        start=start, end=end, coordinator_id="coordinator", at=11)
        self.assertEqual(finished["execution_use"][0]["end"], end)
        self.assertEqual(record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                         start=start, coordinator_id="coordinator", at=0), finished)

    def test_execution_use_end_is_immutable_and_conflict_evidence_commits(self):
        fixture, measurement, execution = self.use_fixture()
        start = self.use_boundary(8)
        record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                             start=start, coordinator_id="coordinator", at=8)
        with self.assertRaises(IdentityConflict) as conflict:
            record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                 start=self.use_boundary(9), coordinator_id="coordinator", at=9)
        self.assertIsNotNone(conflict.exception.issue_id)
        saved = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                     start=start, end=self.use_boundary(10), coordinator_id="coordinator", at=10)
        with self.assertRaises(IdentityConflict) as conflict:
            record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                 start=start, end=self.use_boundary(11), coordinator_id="coordinator", at=11)
        with database(fixture.store) as db:
            row = db.execute("SELECT evaluation_run_id,evidence_blob FROM evaluation_evidence_issues WHERE issue_id=?",
                             (conflict.exception.issue_id,)).fetchone()
            self.assertEqual(row["evaluation_run_id"], fixture.run)
            self.assertEqual(read_json(db, row["evidence_blob"])["measurement_id"], measurement["measurement_id"])
        from optpilot._evaluation_measurements import read_measurement
        self.assertEqual(read_measurement(fixture.store, measurement["measurement_id"]), saved)

    def test_shared_execution_has_independent_use_and_disjoint_reuse_intervals(self):
        fixture, measurement, execution = self.use_fixture()
        other = fixture.admit(fixture.request(submission_id="second-measurement"))
        add_execution_links(fixture.store, execution["execution_id"], [{"kind": "measurement", "id": other["measurement_id"]}], at=7)
        start, end = self.use_boundary(8), self.use_boundary(10)
        first = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                     start=start, end=end, coordinator_id="coordinator", at=11)
        shared = record_execution_use(fixture.store, other["measurement_id"], execution["execution_id"],
                                      start=self.use_boundary(9), coordinator_id="coordinator", at=11)
        self.assertEqual(len(shared["execution_use"]), 1)
        with self.assertRaisesRegex(ValueError, "prior actual-use"):
            record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                 start=self.use_boundary(9), end=self.use_boundary(12), coordinator_id="coordinator", at=12)
        reused = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                      start=self.use_boundary(12), coordinator_id="coordinator", at=12)
        self.assertEqual(reused["execution_use"][0], first["execution_use"][0])
        self.assertEqual(len(reused["execution_use"]), 2)

    def test_actual_use_can_continue_after_measurement_end_without_rewriting_end(self):
        from optpilot._evaluation_measurements import confirm_control_change, finish_measurement, request_measurement_close

        fixture, measurement, execution = self.use_fixture(running=True)
        start = self.use_boundary(12)
        record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                             start=start, coordinator_id="coordinator", at=12)
        request_measurement_close(fixture.store, measurement["measurement_id"], "procedure", coordinator_id="coordinator", at=13)
        control = fixture.control(measurement, False, reported=self.use_boundary(13))
        confirm_control_change(fixture.store, adapter_journal_id=control, coordinator_id="coordinator", at=14)
        sealed = finish_measurement(fixture.store, measurement["measurement_id"], coordinator_id="coordinator",
                                    boundary=self.use_boundary(15), at=15)
        updated = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                       start=start, end=self.use_boundary(20), coordinator_id="coordinator", at=20)
        self.assertEqual(updated["end"], sealed["end"])
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["execution_use"][0]["end"], self.use_boundary(20))

    def test_execution_use_validates_link_coordinator_boundaries_and_recording_time(self):
        fixture, measurement, execution = self.use_fixture()
        other = fixture.admit(fixture.request(submission_id="unlinked-measurement"))
        for changes, expected in (({"measurement_id": other["measurement_id"]}, "explicit link"),
                                  ({"coordinator_id": "wrong"}, "coordinator"),
                                  ({"start": self.use_boundary(8, 1)}, "position"),
                                  ({"start": self.use_boundary(6)}, "admission"),
                                  ({"end": self.use_boundary(7)}, "precede"),
                                  ({"at": 7}, "prerequisites"),
                                  ({"start": {**self.use_boundary(8), "extra": None}}, "Boundary"),
                                  ({"start": self.use_boundary(float("nan"))}, "JSON")):
            arguments = {"measurement_id": measurement["measurement_id"], "execution_id": execution["execution_id"],
                         "start": self.use_boundary(8), "coordinator_id": "coordinator", "at": 9, **changes}
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                record_execution_use(fixture.store, **arguments)
        from optpilot._evaluation_measurements import read_measurement
        self.assertEqual(read_measurement(fixture.store, measurement["measurement_id"])["execution_use"], [])

    def test_execution_use_exact_retry_after_run_seal_but_no_new_facts(self):
        fixture, measurement, execution = self.use_fixture()
        start, end = self.use_boundary(8), self.use_boundary(9)
        saved = record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                     start=start, end=end, coordinator_id="coordinator", at=10)
        with database(fixture.store) as db, transaction(db):
            # This test checks the mutation fence independently of lifecycle
            # closure prerequisites, which have their own integration coverage.
            db.execute("UPDATE evaluation_runs SET activity_ended_at=11,sealed_at=12 WHERE id=?", (fixture.run,))
        self.assertEqual(record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                         start=start, end=end, coordinator_id="coordinator", at=0), saved)
        with self.assertRaisesRegex(ValueError, "sealed Evaluation"):
            record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                 start=self.use_boundary(13), coordinator_id="coordinator", at=13)

    def test_parallel_execution_use_retries_have_one_interval_and_one_end(self):
        fixture, measurement, execution = self.use_fixture()

        def save(end=None):
            return record_execution_use(fixture.store, measurement["measurement_id"], execution["execution_id"],
                                        start=self.use_boundary(8), end=end, coordinator_id="coordinator", at=10)

        with ThreadPoolExecutor(max_workers=4) as pool:
            starts = list(pool.map(lambda _: save(), range(4)))
        self.assertTrue(all(value == starts[0] for value in starts))
        with ThreadPoolExecutor(max_workers=4) as pool:
            ends = list(pool.map(lambda _: save(self.use_boundary(9)), range(4)))
        self.assertTrue(all(value == ends[0] for value in ends))
        self.assertEqual(len(ends[0]["execution_use"]), 1)

    def test_runtime_use_retains_original_start_and_requires_explicit_end_observation(self):
        fixture, measurement, execution = self.use_fixture()
        with database(fixture.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET boundary_json=? WHERE system_id=?",
                       (encode(self.use_boundary(7, system_time=123)), measurement["system_id"]))
        with patch("optpilot._execution_use_runtime.finite_time", return_value=8):
            saved = observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"])[0]
        self.assertEqual(saved["execution_use"], [{"execution_id": execution["execution_id"], "start": self.use_boundary(8)}])
        # A controller that stopped after begin but before submit reopens the
        # same first boundary; no backend acceptance was fabricated.
        with patch("optpilot._execution_use_runtime.finite_time", return_value=9):
            retry = observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"])[0]
        self.assertEqual(retry, saved)
        self.assertEqual(read_execution(fixture.store, execution["execution_id"])["state"]["status"], "submitted")
        update_execution(fixture.store, execution["execution_id"], state=self.state("succeeded"), at=10)
        with patch("optpilot._execution_use_runtime.finite_time", return_value=11):
            still_open = observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"])[0]
        self.assertNotIn("end", still_open["execution_use"][0])
        with patch("optpilot._execution_use_runtime.finite_time", return_value=12):
            ended = observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"], finished=True)[0]
        self.assertEqual(ended["execution_use"][0]["end"], self.use_boundary(12))
        self.assertEqual(read_execution(fixture.store, execution["execution_id"])["result"]["status"], "pending")
        self.assertEqual(observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"], finished=True)[0], ended)

    def test_runtime_use_rejects_inferred_start_unlinked_measurements_and_clock_rewind(self):
        fixture, measurement, execution = self.use_fixture()
        with self.assertRaisesRegex(ValueError, "original recorded start"):
            observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"], finished=True)
        other = fixture.admit(fixture.request(submission_id="unlinked-use"))
        with self.assertRaisesRegex(ValueError, "explicit measurement link"):
            observe_execution_use(fixture.store, [measurement["measurement_id"], other["measurement_id"]], execution["execution_id"])
        from optpilot._evaluation_measurements import read_measurement
        self.assertEqual(read_measurement(fixture.store, measurement["measurement_id"])["execution_use"], [])
        with database(fixture.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET boundary_json=? WHERE system_id=?",
                       (encode(self.use_boundary(20)), measurement["system_id"]))
        with patch("optpilot._execution_use_runtime.finite_time", return_value=19), self.assertRaisesRegex(ValueError, "known system boundary"):
            observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"])
        self.assertEqual(read_measurement(fixture.store, measurement["measurement_id"])["execution_use"], [])

    def test_parallel_runtime_use_keeps_one_first_begin_and_end(self):
        fixture, measurement, execution = self.use_fixture()
        with ThreadPoolExecutor(max_workers=4) as pool:
            starts = list(pool.map(lambda _: observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"]), range(4)))
        self.assertTrue(all(value == starts[0] for value in starts))
        with ThreadPoolExecutor(max_workers=4) as pool:
            ends = list(pool.map(lambda _: observe_execution_use(fixture.store, [measurement["measurement_id"]], execution["execution_id"], finished=True), range(4)))
        self.assertTrue(all(value == ends[0] for value in ends))
        self.assertEqual(len(ends[0][0]["execution_use"]), 1)

    def test_runtime_use_conflict_rolls_back_entire_measurement_batch_but_keeps_issue(self):
        from optpilot import _execution_use_runtime as runtime_use
        from optpilot._evaluation_measurements import read_measurement

        fixture, measurement, execution = self.use_fixture()
        other = fixture.admit(fixture.request(submission_id="conflicting-use"))
        add_execution_links(fixture.store, execution["execution_id"], [{"kind": "measurement", "id": other["measurement_id"]}], at=7)
        previous = record_execution_use(fixture.store, other["measurement_id"], execution["execution_id"],
                                        start=self.use_boundary(8), coordinator_id="coordinator", at=8)
        original = runtime_use._record_execution_use

        def conflicting(db, identity, execution_id, **kwargs):
            if identity == other["measurement_id"]:
                # Fault injection at the write boundary: exercise the real
                # record API's conflict/evidence path after the first write.
                first = db.execute("SELECT 1 FROM evaluation_execution_uses WHERE measurement_id=?",
                                   (measurement["measurement_id"],)).fetchone()
                self.assertIsNotNone(first)
                kwargs["start"] = self.use_boundary(9)
            return original(db, identity, execution_id, **kwargs)

        with patch("optpilot._execution_use_runtime.finite_time", return_value=10), \
             patch("optpilot._execution_use_runtime._record_execution_use", side_effect=conflicting), \
             self.assertRaises(IdentityConflict) as caught:
            observe_execution_use(fixture.store, [measurement["measurement_id"], other["measurement_id"]], execution["execution_id"])
        self.assertEqual(read_measurement(fixture.store, measurement["measurement_id"])["execution_use"], [])
        self.assertEqual(read_measurement(fixture.store, other["measurement_id"]), previous)
        with database(fixture.store) as db:
            issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (caught.exception.issue_id,)).fetchone()
            self.assertIsNotNone(issue)
            self.assertEqual(read_json(db, issue["evidence_blob"])["measurement_id"], other["measurement_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM evaluation_evidence_issues WHERE kind='identity_conflict'").fetchone()[0], 1)

    def test_runtime_use_second_validation_failure_rolls_back_first_begin(self):
        from optpilot._evaluation_measurements import admit_measurement, read_measurement

        fixture, measurement, execution = self.use_fixture()
        journal = fixture.journal(fixture.request(submission_id="later-measurement"))
        other = admit_measurement(fixture.store, service_journal_id=journal, coordinator_id="coordinator", at=12)
        add_execution_links(fixture.store, execution["execution_id"], [{"kind": "measurement", "id": other["measurement_id"]}], at=7)
        with patch("optpilot._execution_use_runtime.finite_time", return_value=10), self.assertRaisesRegex(ValueError, "admission"):
            observe_execution_use(fixture.store, [measurement["measurement_id"], other["measurement_id"]], execution["execution_id"])
        for identity in (measurement["measurement_id"], other["measurement_id"]):
            self.assertEqual(read_measurement(fixture.store, identity)["execution_use"], [])


if __name__ == "__main__":
    unittest.main()
