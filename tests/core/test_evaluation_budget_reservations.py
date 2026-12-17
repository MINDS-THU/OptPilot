"""Cumulative budget holds serialize admission and retain unclear native costs."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
import unittest
from unittest.mock import patch

import test_evaluation_usage_allocations as usage_fixture
import test_evaluation_measurements as measurement_fixture
from optpilot._evaluation_budget_reservations import (
    BudgetAdmissionRejected, budget_allocation_cause, budget_allocation_input, candidate_no_dispatch_proof,
    find_budget_reservation, read_budget_reservation,
    reject_budget_preparation, reserve_execution_budget, settle_execution_budget, stage_budget_submission,
)
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import add_execution_links, prepare_execution, read_execution, record_usage, update_execution
from optpilot._evaluation_store import IdentityConflict
from optpilot._evaluation_usage_allocations import attribute_usage, usage_total
from optpilot._experiment_store import read_database
from optpilot._evaluation_requests import accept_request
from optpilot._evaluation_lifecycle import begin_candidate_close, finish_candidate_close, evaluation_close_blockers
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation, admit_candidate, read_actor, read_evaluation, record_actor_state


def limit(value, enforcement="admission", participant=None):
    result = {"meter": "tokens", "limit": value, "enforcement": enforcement}
    if participant is not None:
        result["participant"] = participant
    return result


class EvaluationBudgetReservationsTest(unittest.TestCase):
    def ledger(self, *limits):
        self.fixture = usage_fixture.EvaluationUsageAllocationsTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setup_ledger(limits)
        self.run = self.fixture.run
        self.store = self.fixture.store
        self.description = {"backend_id": "budget-backend", "config_schema": True, "input_schema": True,
                            "request_schema": True, "result_schema": True, "tools": {},
                            "meters": {"tokens": {"unit": "token", "enforcement": ["hard", "admission"]}}}

    @staticmethod
    def preparation(estimate, *, request="initial"):
        estimates = {} if estimate is None else {"tokens": estimate}
        return {"ready": True, "issues": [], "request": request, "estimates": estimates, "versions": []}

    def reserve(self, identity, *, estimate=1, grant=None, participants=(), at=9, **changes):
        arguments = {"reservation_id": identity, "submission_id": identity, "backend_description": self.description,
                     "input": None, "prepared": self.preparation(estimate), "participants": participants,
                     "measurement_ids": [self.fixture.measurements[name] for name in participants],
                     "hard_grants": {} if grant is None else {"tokens": grant}, "at": at}
        arguments.update(changes)
        return reserve_execution_budget(self.store, self.run, **arguments)

    def execution(self, hold, **changes):
        scope = hold["input"]["measurement_ids"]
        args = dict(submission_id=hold["submission_id"],
            backend_binding={"adapter": self.fixture.program, "config": None, "credentials": {}},
            backend_description=self.description, input=None, prepared=self.preparation(1, request="checked"),
            links=[{"kind": "evaluation_run", "id": self.run}, *({"kind": "measurement", "id": m} for m in scope)],
            at=10)
        return prepare_execution(self.store, **(args | changes))["execution_id"]

    def stage(self, hold, execution):
        return stage_budget_submission(self.store, hold["reservation_id"], execution_id=execution,
                                       applied_limits=hold["plan"]["applied_limits"], at=11)

    def has_execution(self, submission_id):
        with read_database(self.store) as db:
            return db.execute("SELECT 1 FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                              (self.description["backend_id"], submission_id)).fetchone() is not None

    def reject(self, identity):
        return reject_budget_preparation(self.store, identity, prepared={"ready": False, "issues": ["unsupported"],
                                         "estimates": {}, "versions": []}, at=12)

    def settle(self, identity, *ids):
        execution = read_budget_reservation(self.store, identity)["execution_id"]
        return settle_execution_budget(self.store, identity, final_cost_ids=ids, at=16,
                                       metering_evidence={"complete": True, "execution_id": execution})

    def estimate_computation(self, identity, participants, estimate, shares):
        allocation = budget_allocation_input(identity, "tokens", estimate, participants=participants,
                                             measurement_ids=[self.fixture.measurements[name] for name in participants])
        computation = admit_computation(self.store, self.run, purpose="budget_estimate_allocation",
            owner_version=self.fixture.evaluation, function_pointer="/spec/budget/allocate",
            cause_key=budget_allocation_cause(self.run, identity, "tokens"), input=allocation, resolution={})
        identifier = computation["computation_id"]
        finish_computation(self.store, identifier, output=shares, at=8)
        return {"tokens": identifier}

    def test_admission_estimate_and_exclusive_hard_grant_remain_distinct(self):
        self.ledger(limit(5), limit(3, "hard"), limit(9, "hard"))
        with self.assertRaisesRegex(BudgetAdmissionRejected, "estimate"):
            self.reserve("missing-estimate", estimate=None, grant=2)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "explicit exclusive grant"):
            self.reserve("missing-grant", estimate=2)
        hold = self.reserve("first", estimate=4, grant=2)
        self.assertEqual(hold["plan"]["applied_limits"], [{"meter": "tokens", "enforcement": "admission", "limit": 4},
                            {"meter": "tokens", "enforcement": "hard", "limit": 2}])
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Insufficient hard"):
            self.reserve("second", estimate=1, grant=2)
        with self.assertRaises(IdentityConflict):
            self.reserve("first", estimate=4, grant=1)
        self.assertEqual(self.reserve("first", estimate=4, grant=2, at=20), hold)
        released = self.reject("first")
        self.assertEqual(self.reject("first"), released)
        self.assertEqual(self.reserve("first", estimate=4, grant=2, at=21), released)
        self.assertIsNone(self.reserve("second", estimate=1, grant=2, at=13)["closed_at"])

    def test_parallel_holds_share_capacity_and_same_identity_replays(self):
        self.ledger(limit(10))
        barrier = Barrier(2)

        def contend(identity):
            barrier.wait()
            try:
                return self.reserve(identity, estimate=6)
            except BudgetAdmissionRejected:
                return None

        with ThreadPoolExecutor(2) as pool:
            competing = list(pool.map(contend, ("one", "two")))
        self.assertEqual(sum(item is not None for item in competing), 1)
        winner = next(item for item in competing if item is not None)
        with ThreadPoolExecutor(4) as pool:
            repeat = list(pool.map(lambda _: self.reserve(winner["reservation_id"], estimate=6), range(5)))
        self.assertEqual(repeat, [winner] * 5)
        self.assertEqual(self.reserve("balance", estimate=4)["plan"]["scopes"][0]["held"], 4)

    def test_shared_admission_requires_estimate_proof_and_hard_uses_full_worst_case(self):
        self.ledger(limit(3, participant="participant"), limit(2, participant="other"),
                    limit(3, "hard", "participant"), limit(3, "hard", "other"))
        participants = ("participant", "other")
        with self.assertRaisesRegex(BudgetAdmissionRejected, "confirmed allocation"):
            self.reserve("shared", estimate=4, grant=3, participants=participants)
        proof = self.estimate_computation("shared", participants, 4, {"participant": 3, "other": 1})
        with self.assertRaisesRegex(BudgetAdmissionRejected, "exact CostAllocationInput"):
            self.reserve("wrong-identity", estimate=4, grant=3, participants=participants, allocation_computations=proof)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Insufficient hard"):
            self.reserve("shared", estimate=4, grant=4, participants=participants, allocation_computations=proof)
        hold = self.reserve("shared", estimate=4, grant=3, participants=participants, allocation_computations=proof)
        self.assertEqual({(scope["participant"], scope["enforcement"]): scope["held"] for scope in hold["plan"]["scopes"]},
                         {("participant", "hard"): 3, ("other", "hard"): 3,
                          ("participant", "admission"): 3, ("other", "admission"): 1})

    def test_uncertain_dispatch_and_unattributed_cost_retain_capacity_until_settled(self):
        self.ledger(limit(10, "hard"))
        hold = self.reserve("first", estimate=None, grant=6)
        execution = self.execution(hold)
        with self.assertRaisesRegex(ValueError, "possibly dispatched"):
            self.reject("first")
        with self.assertRaisesRegex(ValueError, "exact AppliedLimit"):
            stage_budget_submission(self.store, "first", execution_id=execution, applied_limits=[], at=11)
        staged = self.stage(hold, execution)
        self.assertEqual(self.stage(hold, execution), staged)
        with self.assertRaisesRegex(ValueError, "confirmed terminal"):
            self.settle("first")
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Insufficient hard"):
            self.reserve("second", estimate=None, grant=5, at=12)
        record_usage(self.store, execution, {"cost_id": "partial", "amount": 4, "meter": "tokens", "record_ids": []}, at=12)
        update_execution(self.store, execution, state={"status": "cancelled", "uncertainty": False, "native": None}, at=13)
        with self.assertRaisesRegex(ValueError, "all reported costs"):
            self.settle("first")
        with self.assertRaisesRegex(ValueError, "prior confirmed cost attribution"):
            self.settle("first", "partial")
        with self.assertRaisesRegex(BudgetAdmissionRejected, "confirmed Evaluation attribution"):
            self.reserve("second", estimate=None, grant=4, at=13)
        self.fixture.attribute(execution, cost="partial", at=13)
        # Four observed and two still held permit a separate grant of four.
        self.reserve("second", estimate=None, grant=4, at=14)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Insufficient hard"):
            self.reserve("third", estimate=None, grant=2, at=15)
        settled = self.settle("first", "partial")
        self.assertEqual(settled["closing"]["hard_overruns"], [])
        self.assertEqual(self.settle("first", "partial"), settled)
        self.assertEqual(read_budget_reservation(self.store, "first"), settled)
        self.reserve("third", estimate=None, grant=2, at=17)

    def test_confirmed_overrun_remains_cost_and_evidence_after_settlement(self):
        self.ledger(limit(9, "hard"))
        hold = self.reserve("first", grant=5)
        execution = self.execution(hold)
        self.stage(hold, execution)
        record_usage(self.store, execution, {"cost_id": "overrun", "amount": 7, "meter": "tokens", "record_ids": []}, at=12)
        self.fixture.attribute(execution, cost="overrun", at=13)
        update_execution(self.store, execution, state={"status": "succeeded", "uncertainty": False, "native": None}, at=14)
        settled = self.settle("first", "overrun")
        self.assertEqual(settled["closing"]["hard_overruns"], [{"meter": "tokens", "participant": None}])
        self.assertIn("issue_id", settled["closing"])
        with self.assertRaisesRegex(BudgetAdmissionRejected, "Insufficient hard"):
            self.reserve("second", grant=3, at=17)
        self.reserve("second", grant=2, at=17)

    def test_second_preparation_cannot_use_different_work_under_the_same_hold(self):
        self.ledger(limit(10))
        hold = self.reserve("first", estimate=1, input={"count": 1})
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(hold, input={"count": 5})
        self.assertFalse(self.has_execution("first"))
        self.assertIsNone(read_budget_reservation(self.store, "first")["execution_id"])

    def test_execution_creation_requires_open_hold_for_relevant_meters_only(self):
        self.ledger(limit(10, participant="participant"))
        tentative = {"submission_id": "unheld", "input": {"measurement_ids": []}}
        participant_link = [{"kind": "measurement", "id": self.fixture.measurements["participant"]}]
        with self.assertRaisesRegex(BudgetAdmissionRejected, "original open cumulative budget reservation"):
            self.execution(tentative, links=participant_link)
        self.assertFalse(self.has_execution("unheld"))
        unaffected_scope = [{"kind": "measurement", "id": self.fixture.measurements["other"]}]
        self.execution(tentative, links=unaffected_scope)
        self.execution({**tentative, "submission_id": "unmetered"}, links=participant_link,
                       backend_description={**self.description, "meters": {}}, prepared=self.preparation(None))
        reserved = self.reserve("reserved", participants=["participant"])
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(reserved, links=unaffected_scope)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(reserved, links=[{"kind": "evaluation_run", "id": self.fixture.foreign_run}])
        with self.assertRaisesRegex(BudgetAdmissionRejected, "one confirmed Evaluation owner"):
            self.execution(reserved, links=[])
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(reserved, backend_description={**self.description, "meters": {}},
                           prepared=self.preparation(None))

    def test_late_link_cannot_add_an_unreserved_participant(self):
        self.ledger(limit(2, participant="participant"))
        execution = self.execution({"submission_id": "unheld", "input": {"measurement_ids": []}})
        link = {"kind": "measurement", "id": self.fixture.measurements["other"]}
        before = add_execution_links(self.store, execution, [link], at=11)
        limited = {"kind": "measurement", "id": self.fixture.measurements["participant"]}
        with self.assertRaisesRegex(BudgetAdmissionRejected, "original open cumulative budget reservation"):
            add_execution_links(self.store, execution, [limited], at=12)
        self.assertEqual(read_execution(self.store, execution), before | {"related_execution_ids": []})

    def test_late_links_preserve_the_scope_of_staged_and_settled_reservations(self):
        self.ledger(limit(2))
        first = {"kind": "measurement", "id": self.fixture.measurements["participant"]}
        other = {"kind": "measurement", "id": self.fixture.measurements["other"]}
        child = self.execution({"submission_id": "child", "input": {"measurement_ids": []}}, links=[first],
            backend_description={**self.description, "meters": {}},
            prepared=self.preparation(None))
        hold = self.reserve("reserved", participants=("participant",), estimate=2)
        execution = self.execution(hold, links=[{"kind": "execution", "id": child}])
        staged = self.stage(hold, execution)
        self.assertEqual(add_execution_links(self.store, execution, [first], at=12)["links"],
                         [{"kind": "execution", "id": child}, first])
        before = read_execution(self.store, child)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            add_execution_links(self.store, child, [other], at=13)
        self.assertEqual(read_execution(self.store, child), before)
        self.assertEqual(read_budget_reservation(self.store, "reserved"), staged)
        update_execution(self.store, execution, state={"status": "succeeded", "uncertainty": False, "native": None}, at=14)
        settled = self.settle("reserved")
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            add_execution_links(self.store, execution, [other], at=17)
        self.assertEqual(read_budget_reservation(self.store, "reserved"), settled)

    def test_execution_requires_matching_scope_and_replays_its_original_identity(self):
        self.ledger(limit(10))
        reservation = self.reserve("first", participants=["participant"])
        other_measurement = self.fixture.measurements["other"]
        wrong_scope = [{"kind": "evaluation_run", "id": self.run}, {"kind": "measurement", "id": other_measurement}]
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(reservation, links=wrong_scope)
        alien_owner = [{"kind": "evaluation_run", "id": self.fixture.foreign_run},
                       {"kind": "evaluation_run", "id": self.run}]
        with self.assertRaisesRegex(BudgetAdmissionRejected, "one confirmed Evaluation owner"):
            self.execution(reservation, links=alien_owner)
        with self.assertRaisesRegex(BudgetAdmissionRejected, "identity and scope"):
            self.execution(reservation, prepared={**self.preparation(1), "versions": ["changed"]})
        self.assertFalse(self.has_execution("first"))

        execution = self.execution(reservation)
        self.assertEqual(self.execution(reservation), execution)
        self.stage(reservation, execution)
        self.assertEqual(self.execution(reservation), execution)
        update_execution(self.store, execution, state={"status": "succeeded", "uncertainty": False, "native": None}, at=12)
        self.settle("first")
        self.assertEqual(self.execution(reservation, at=17), execution)
        released = self.reserve("released", participants=["participant"])
        self.reject("released")
        with self.assertRaisesRegex(BudgetAdmissionRejected, "original open cumulative budget reservation"):
            self.execution(released, at=13)


class CandidateLifetimeBudgetTest(unittest.TestCase):
    def ledger(self, cap=1, *, bindings=1):
        self.fixture = fixture = measurement_fixture.EvaluationMeasurementTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store = fixture.store
        task = deepcopy(fixture.task_doc)
        if bindings == 2:
            task["spec"]["decisions"]["other"] = deepcopy(task["spec"]["decisions"]["choose"])
        self.task = fixture.save(task, "lifetime-task")
        instance = deepcopy(fixture.instance_doc)
        instance["spec"]["task"] = self.task
        self.instance = fixture.save(instance, "lifetime-instance")
        definition = deepcopy(fixture.candidate_doc)
        implementation = definition["spec"]["implementations"][0]
        implementation["task"] = self.task
        names = ("choose", "other") if bindings == 2 else ("choose",)
        implementation["bindings"] = {name: {"kind": "program", "decisions": [name], "program": fixture.fixture.program,
                                                   "options": None} for name in names}
        self.candidate = fixture.save(definition, "lifetime-candidate")
        evaluation = deepcopy(fixture.evaluation_doc)
        evaluation["spec"]["participants"] = {"participant": self.candidate}
        evaluation["spec"]["instances"] = [self.instance]
        evaluation["spec"]["assignments"][0]["instances"] = [self.instance]
        evaluation["spec"]["budget"]["limits"] = [{"meter": "docker_execution_count", "enforcement": mode, "limit": cap}
                                                       for mode in ("hard", "admission")]
        ref = fixture.save(evaluation, "lifetime-evaluation")
        self.binding = {"adapter": fixture.fixture.program, "config": None, "credentials": {}}
        self.description = {"backend_id": "candidate-count", "config_schema": True, "input_schema": True,
                            "request_schema": True, "result_schema": True, "tools": {},
                            "meters": {"docker_execution_count": {"unit": "executions", "enforcement": ["hard", "admission"]}}}
        runtime = measurement_fixture.document("RuntimeSettings", {"backends": {"candidate": self.binding},
            "participants": {"participant": {"candidate": "candidate"}}})
        self.run = allocate_evaluation(self.store, ref, runtime, run_id="lifetime-run", at=1)["id"]
        admit_evaluation(self.store, self.run, resolution={}, at=2)
        fixture.run = self.run
        fixture.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        self.journal = accept_request(self.store, channel="service", scope_id=fixture.procedure, actor_run_id=fixture.procedure,
            evaluation_run_id=self.run, request_id="start", method="start_candidate", params={"participant": "participant",
                "candidate": self.candidate, "task": self.task}, at=3)["journal_id"]
        self.resolutions, self.budgets = {}, {}
        for name in names:
            actor = "actor-lifetime-" + name
            native = {"program": fixture.fixture.program, "sdk": fixture.fixture.program["source"], "resources": [],
                "start": {"message_id": "program-started:" + actor, "sequence": 1, "payload": {"type": "program_started",
                    "program_run_id": actor, "role": "candidate", "options": None}}}
            self.resolutions[name] = {"backend_binding": self.binding, "backend_description": self.description,
                "service_journal_id": self.journal, "program": native["program"], "sdk": native["sdk"],
                "resources": [], "options": None}
            self.budgets[name] = {"actor_id": actor, "input": native, "prepared": {"ready": True, "issues": [],
                "estimates": {"docker_execution_count": 1}, "versions": [], "request": native}}

    def admit(self):
        return admit_candidate(self.store, self.run, "participant", self.candidate, self.task,
            candidate_run_id="candidate-lifetime", resolutions=self.resolutions, _program_budgets=self.budgets, at=4)

    def counts(self):
        with read_database(self.store) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table} WHERE evaluation_run_id=?", (self.run,)).fetchone()[0]
                for table in ("evaluation_candidate_runs", "evaluation_actors", "evaluation_budget_reservations"))

    def test_all_program_holds_and_actors_admit_atomically(self):
        self.ledger(cap=1, bindings=2)
        with self.assertRaises(BudgetAdmissionRejected):
            self.admit()
        self.assertEqual(self.counts(), (0, 1, 0))

    def test_lifetime_scope_grows_only_with_its_verified_measurement_uses(self):
        self.ledger(cap=1)
        admitted = self.admit()
        self.assertEqual(admitted, self.admit())
        actor = admitted["bindings"]["choose"]
        self.assertEqual(self.counts(), (1, 2, 1))
        submission = "candidate-program:" + actor
        hold = find_budget_reservation(self.store, self.description["backend_id"], submission)
        self.assertEqual(hold["input"]["program_actor_id"], actor)
        self.assertEqual(hold["input"]["measurement_ids"], [])
        budget = self.budgets["choose"]
        execution = prepare_execution(self.store, submission_id=submission, backend_binding=self.binding, backend_description=self.description,
            input=budget["input"], prepared=budget["prepared"], cause_journal_id=self.journal,
            links=[{"kind": "evaluation_run", "id": self.run}, {"kind": "program_run", "id": actor}], at=5)["execution_id"]
        stage_budget_submission(self.store, hold["reservation_id"], execution_id=execution,
            applied_limits=hold["plan"]["applied_limits"], at=5)
        self.fixture.fixture.open("lifetime-connection", system="lifetime-system", run=self.run)
        measurement = self.fixture.admit(self.fixture.request(submission_id="lifetime-use", instance=self.instance,
            candidate_run_id=admitted["id"], connection_id="lifetime-connection"))["measurement_id"]
        link = {"kind": "measurement", "id": measurement}
        add_execution_links(self.store, execution, [link], at=7)
        with self.assertRaises(ValueError):
            add_execution_links(self.store, execution, [{"kind": "measurement", "id": "foreign"}], at=7)
        update_execution(self.store, execution, state={"status": "succeeded", "uncertainty": False, "native": None}, at=8)
        usage = {"cost_id": "candidate-count-once", "meter": "docker_execution_count", "amount": 1, "record_ids": []}
        record_usage(self.store, execution, usage, at=8)
        attribute_usage(self.store, self.run, usage["cost_id"], execution_id=execution,
            participants=["participant"], measurement_ids=[measurement], at=8)
        evidence = {"complete": True, "execution_id": execution}
        with self.assertRaisesRegex(ValueError, "activity end"):
            settle_execution_budget(self.store, hold["reservation_id"], final_cost_ids=[usage["cost_id"]], metering_evidence=evidence, at=9)
        record_actor_state(self.store, actor, {"status": "succeeded", "uncertainty": False,
            "execution_ids": [execution], "candidates": None}, at=9)
        settled = settle_execution_budget(self.store, hold["reservation_id"], final_cost_ids=[usage["cost_id"]], metering_evidence=evidence, at=10)
        self.assertEqual(settled["closing"]["measurement_ids"], [measurement])
        self.assertEqual(settled, settle_execution_budget(self.store, hold["reservation_id"], final_cost_ids=[usage["cost_id"]],
            metering_evidence=evidence, at=10))
        self.assertEqual(usage_total(self.store, self.run, "docker_execution_count", participant="participant")["amount"], 1)

    def test_limited_preparation_rejection_releases_hold_and_ends_only_its_original_actor(self):
        self.ledger(cap=1)
        admitted = self.admit()
        actor = admitted["bindings"]["choose"]
        submission = "candidate-program:" + actor
        hold = find_budget_reservation(self.store, self.description["backend_id"], submission)
        begin_candidate_close(self.store, admitted["id"], at=5)
        with self.assertRaisesRegex(ValueError, "termination"):
            finish_candidate_close(self.store, admitted["id"], at=5)
        rejected = {"ready": False, "issues": ["The limited preparation was rejected."], "versions": [], "estimates": {}}
        state = {"status": "rejected", "uncertainty": False, "execution_ids": [], "candidates": None}
        with self.assertRaisesRegex(ValueError, "distinct known backend executions"):
            record_actor_state(self.store, actor, state, at=6)
        self.assertIsNone(candidate_no_dispatch_proof(self.store, actor))
        with patch("optpilot._evaluation_results._refresh_report_if_supported", side_effect=RuntimeError("controller interrupted")):
            with self.assertRaisesRegex(RuntimeError, "controller interrupted"):
                reject_budget_preparation(self.store, hold["reservation_id"], prepared=rejected, at=6)
        self.assertIsNone(read_budget_reservation(self.store, hold["reservation_id"])["closed_at"])
        self.assertIsNone(read_actor(self.store, actor)["activity_ended_at"])
        closed = reject_budget_preparation(self.store, hold["reservation_id"], prepared=rejected, at=6)
        self.assertEqual(closed, reject_budget_preparation(self.store, hold["reservation_id"], prepared=rejected, at=7))
        self.assertEqual(read_actor(self.store, actor)["state"], state)
        self.assertEqual(candidate_no_dispatch_proof(self.store, actor), closed)
        self.assertEqual(finish_candidate_close(self.store, admitted["id"], at=8)["closed_at"], 8)
        with read_database(self.store) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM evaluation_executions WHERE submission_id=?", (submission,)).fetchone())
        paths = {item["path"] for item in evaluation_close_blockers(self.store, self.run)}
        self.assertNotIn("actors/" + actor, paths)
        self.assertNotIn("budget_reservations/" + hold["reservation_id"], paths)


if __name__ == "__main__":
    unittest.main()
