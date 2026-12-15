"""Observed costs retain a single Evaluation attribution and durable split evidence."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, localcontext
import unittest
from unittest.mock import patch

import test_evaluation_measurements as measurement_fixture
from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_executions import add_execution_links, prepare_execution, read_execution, record_usage
from optpilot._evaluation_store import IdentityConflict, read_json
from optpilot._evaluation_usage_allocations import (
    attribute_usage, read_usage_allocation, settle_usage_allocation, usage_allocation_cause, usage_total,
)
from optpilot._experiment_store import database
from optpilot.evaluation_ledger import admit_candidate, read_evaluation


class EvaluationUsageAllocationsTest(unittest.TestCase):
    def setUp(self):
        self.setup_ledger()

    def setup_ledger(self, limits=()):
        fixture = measurement_fixture.EvaluationMeasurementTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store = fixture.store
        spec = deepcopy(fixture.evaluation_doc)
        spec["spec"]["budget"]["allocate"] = fixture.function
        spec["spec"]["budget"]["limits"] = list(limits)
        spec["spec"]["participants"]["other"] = fixture.candidate
        spec["spec"]["assignments"].append({"participant": "other", "instances": [fixture.instance]})
        self.evaluation = fixture.save(spec, "usage-evaluation")
        self.run = fixture.fixture.launch("usage-run", self.evaluation)
        self.foreign_run = fixture.fixture.run
        fixture.run = self.run
        fixture.procedure = read_evaluation(self.store, self.run)["procedure_run_id"]
        fixture.fixture.open(connection="usage-connection", system="usage-system", run=self.run)
        self.measurements = {}
        for participant in ("participant", "other"):
            candidate = admit_candidate(self.store, self.run, participant, fixture.candidate, fixture.task, at=3)
            request = fixture.request(submission_id=f"measure-{participant}", participant=participant,
                                      candidate_run_id=candidate["id"], connection_id="usage-connection")
            self.measurements[participant] = fixture.admit(request)["measurement_id"]
        self.program = fixture.fixture.program
        self.counter = 0

    def report(self, participants=(), *, cost="cost", amount=0.3, run=None, unit="token", meter="tokens", save=True):
        self.counter += 1
        links = [{"kind": "evaluation_run", "id": run or self.run}]
        links.extend({"kind": "measurement", "id": self.measurements[name]} for name in participants)
        execution = prepare_execution(self.store, submission_id=f"usage-execution-{self.counter}",
            backend_binding={"adapter": self.program, "config": None, "credentials": {}},
            backend_description={"backend_id": "usage-backend", "config_schema": True, "input_schema": True,
                                 "request_schema": True, "result_schema": True, "tools": {},
                                 "meters": {meter: {"unit": unit, "enforcement": []}}},
            input=None, prepared={"ready": True, "issues": [], "request": None, "estimates": {}, "versions": []},
            links=links, at=7)
        usage = {"cost_id": cost, "meter": meter, "amount": amount, "record_ids": []}
        if save:
            record_usage(self.store, execution["execution_id"], usage, at=8)
        return execution["execution_id"]

    def attribute(self, execution, participants=(), *, cost="cost", run=None, at=9, measurements=None):
        if measurements is None:
            measurements = [self.measurements[name] for name in participants]
        return attribute_usage(self.store, run or self.run, cost, execution_id=execution,
                               participants=participants, measurement_ids=measurements, at=at)

    def computation(self, allocation, *, finished_at=10, output=None, error=False, **changes):
        self.counter += 1
        arguments = {"purpose": "usage_allocation", "owner_version": self.evaluation,
                     "function_pointer": "/spec/budget/allocate",
                     "cause_key": usage_allocation_cause(self.run, allocation["cost_id"], str(self.counter)),
                     "input": allocation["input"], "resolution": {}}
        arguments.update(changes)
        row = admit_computation(self.store, self.run, **arguments)
        if finished_at is not None:
            finish_computation(self.store, row["computation_id"], at=finished_at,
                               **({"error": "observed failure"} if error else {"output": output}))
        return row["computation_id"]

    def settle(self, computation, *, cost="cost", at=11):
        return settle_usage_allocation(self.store, self.run, cost, computation_id=computation, at=at)

    def total(self, participant=None, *, run=None):
        return usage_total(self.store, run or self.run, "tokens", participant=participant)

    def test_organizer_and_single_participant_increments_are_counted_once(self):
        organizer = self.attribute(self.report(amount=0.1))
        self.assertEqual(organizer["shares"], {})
        participant = self.report(("participant",), cost="participant-cost", amount=0.2)
        attributed = self.attribute(participant, ("participant",), cost="participant-cost")
        self.assertEqual(attributed["shares"], {"participant": 0.2})
        self.assertEqual(attributed["allocated_at"], 9)
        self.assertEqual(self.total(), {"amount": Decimal("0.3"), "unit": "token", "pending_cost_ids": []})
        self.assertEqual(self.total("participant")["amount"], Decimal("0.2"))
        self.assertEqual(self.total("other")["amount"], Decimal(0))

    def test_shared_cost_stays_pending_and_accepts_exact_decimal_split(self):
        order = ("participant", "other")
        attribution = self.attribute(self.report(order), order)
        self.assertEqual(attribution["input"]["participants"], list(order))
        self.assertIsNone(attribution["shares"])
        self.assertEqual(self.total()["amount"], Decimal("0.3"))
        self.assertEqual(self.total("other")["pending_cost_ids"], ["cost"])
        proof = self.computation(attribution, output={"participant": 0.12, "other": 0.18})
        with localcontext() as context:
            context.prec = 1
            settled = self.settle(proof)
            self.assertEqual(self.total("other"), {"amount": Decimal("0.18"), "unit": "token", "pending_cost_ids": []})
        self.assertEqual(settled["allocated_at"], 11)
        self.assertEqual(settled, read_usage_allocation(self.store, self.run, "cost"))

    def test_mismatched_or_unconfirmed_computation_leaves_split_pending(self):
        participants = ("participant", "other")
        attributed = self.attribute(self.report(participants), participants)
        valid = {"output": {"participant": 0.3}}
        for changes in ({"purpose": "wrong"}, {"cause_key": "wrong"}, {"function_pointer": "/spec/permissions"},
                        {"input": {**attributed["input"], "participants": list(reversed(participants))}},
                        {"finished_at": None}, {"error": True}, {"finished_at": 8}, {"finished_at": 12},
                        {"output": None}, {"output": {"undeclared": 0.3}}, {"output": {"participant": True}},
                        {"output": {"participant": 0.4, "other": -0.1}},
                        {"output": {"participant": 0.1, "other": 0.19999999999999998}}):
            with self.subTest(changes=changes):
                proof = self.computation(attributed, **(valid | changes))
                with self.assertRaises(ValueError):
                    self.settle(proof)
                self.assertEqual(read_usage_allocation(self.store, self.run, "cost"), attributed)

    def test_omitted_share_means_zero_and_a_different_split_conflicts(self):
        participants = ("participant", "other")
        attributed = self.attribute(self.report(participants), participants)
        proof = self.computation(attributed, output={"participant": 0.3})
        settled = self.settle(proof)
        self.assertEqual(self.total("other"), {"amount": Decimal(0), "unit": "token", "pending_cost_ids": []})
        different = self.computation(attributed, output={"other": 0.3})
        with self.assertRaises(IdentityConflict) as rejected:
            self.settle(different)
        self.assertEqual(self.issue(rejected.exception)["attempted"], different)
        self.assertEqual(self.settle(proof, at=99), settled)

    def issue(self, exception):
        with database(self.store) as db:
            row = db.execute("SELECT evidence_blob FROM evaluation_evidence_issues WHERE issue_id=?",
                             (exception.issue_id,)).fetchone()
            self.assertIsNotNone(row)
            return read_json(db, row["evidence_blob"])

    def test_replay_through_a_second_genuine_report_retains_original_input(self):
        participants = ("participant", "other")
        first, second = self.report(participants), self.report(participants[::-1])
        original = self.attribute(first, participants)
        with ThreadPoolExecutor(max_workers=4) as pool:
            replays = list(pool.map(lambda _: self.attribute(second, participants[::-1]), range(6)))
        self.assertEqual(replays, [original] * 6)
        proof = self.computation(original, output={"other": 0.3})
        with ThreadPoolExecutor(max_workers=4) as pool:
            settlements = list(pool.map(lambda _: self.settle(proof), range(6)))
        self.assertEqual(settlements, [settlements[0]] * 6)
        self.assertEqual(self.total()["amount"], Decimal("0.3"))
        with database(self.store) as db:
            for table in ("evaluation_usage", "evaluation_usage_allocations"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)

    def test_foreign_or_nonreporting_executions_cannot_claim_usage(self):
        own = self.report()
        foreign = self.report(run=self.foreign_run)
        nonreporting = self.report(save=False)
        for invalid in (foreign, nonreporting):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.attribute(invalid)
        saved = self.attribute(own)
        with self.assertRaises(IdentityConflict) as rejected:
            self.attribute(foreign, run=self.foreign_run)
        self.assertEqual(self.issue(rejected.exception)["attempted"]["reporting_execution_id"], foreign)
        self.assertEqual(self.total(run=self.foreign_run)["amount"], Decimal(0))
        self.assertEqual(read_usage_allocation(self.store, self.run, "cost"), saved)

    def test_scope_must_match_persisted_links_and_cannot_change_after_attribution(self):
        execution = self.report(("participant",))
        with self.assertRaisesRegex(ValueError, "linked participants and measurements"):
            self.attribute(execution)
        with self.assertRaisesRegex(ValueError, "precedes"):
            self.attribute(execution, ("participant",), at=7.5)
        original = self.attribute(execution, ("participant",))
        nonreporting = self.report(("participant", "other"), save=False)
        with self.assertRaisesRegex(ValueError, "did not report"):
            self.attribute(nonreporting, ("participant", "other"))
        add_execution_links(self.store, execution, [{"kind": "measurement", "id": self.measurements["other"]}], at=10)
        with self.assertRaises(IdentityConflict) as rejected:
            self.attribute(execution, ("participant", "other"), at=11)
        self.assertEqual(self.issue(rejected.exception)["attempted"]["input"]["participants"], ["participant", "other"])
        self.assertEqual(self.attribute(execution, ("participant",), at=11), original)
        self.assertEqual(read_usage_allocation(self.store, self.run, "cost"), original)

    def test_reserved_meters_and_unit_disagreement_do_not_enter_totals(self):
        self.attribute(self.report())
        different_unit = self.report(cost="seconds", amount=2, unit="sec")
        with self.assertRaisesRegex(ValueError, "different unit"):
            self.attribute(different_unit, cost="seconds")
        for reserved in ("trial_count", "wall_time_seconds"):
            with self.subTest(reserved=reserved):
                execution = self.report(cost=reserved, meter=reserved)
                with self.assertRaisesRegex(ValueError, "Built-in usage meters"):
                    self.attribute(execution, cost=reserved)
        self.assertEqual(self.total()["amount"], Decimal("0.3"))


class EvaluationUsageAllocationMigrationTest(unittest.TestCase):
    def test_version_twelve_usage_can_be_attributed_after_upgrade(self):
        case = EvaluationUsageAllocationsTest()
        self.addCleanup(case.doCleanups)
        version_twelve = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:12])
        def legacy_execution_use_rows(db, measurement_id):
            # The fixture has no execution uses. Version 12 stored them in the
            # measurement row, before the current reader's child table existed.
            value = db.execute("SELECT execution_use_json FROM evaluation_measurements WHERE measurement_id=?",
                               (measurement_id,)).fetchone()[0]
            self.assertEqual(value, "[]")
            return []

        # Version 12 writes predate cumulative reservation admission.
        with (patch("optpilot._experiment_store.EXPERIMENT_SCHEMA", version_twelve),
              patch("optpilot._evaluation_budget_reservations._require_reserved_execution"),
              patch("optpilot._evaluation_measurements._execution_use_rows", legacy_execution_use_rows)):
            case.setUp()
            execution = case.report()
            previous = read_execution(case.store, execution)
            with database(case.store) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 12)
                raw = tuple(db.execute("SELECT * FROM evaluation_usage").fetchone())
        saved = case.attribute(execution)
        self.assertEqual(saved["reporting_execution_id"], execution)
        self.assertEqual(read_execution(case.store, execution), previous)
        with database(case.store) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], EXPERIMENT_SCHEMA.version)
            self.assertEqual(tuple(db.execute("SELECT * FROM evaluation_usage").fetchone()), raw)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
