"""Real saved request records, original cuts, allocation CAS and response rights."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
import unittest

import test_evaluation_measurements as fixtures
from test_evaluation_records import message
from optpilot._evaluation_measurements import bind_context_computation
from optpilot._evaluation_program_messages import append_program_message
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request, save_request_progress
from optpilot._evaluation_system_requests import (
    ReplyPermissionError, UnsupportedTransfer, assign_system_request, auto_assign_system_request,
    current_reply_handle, ingest_system_request, list_system_requests, read_reply_handle, read_system_request,
)
from optpilot._evaluation_store import IdentityConflict
from optpilot._experiment_store import database
from optpilot._interaction_services import InteractionProcedureServices
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, read_evaluation


class EvaluationSystemRequestsTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationMeasurementTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f, r = self.f, self.f.fixture
        self.store = f.store
        task = deepcopy(f.task_doc)
        task["spec"]["decisions"]["choose"]["call_mode"] = "both"
        task["spec"]["decisions"]["choose"]["observe"]["schema"] = True
        f.task = f.save(task, "interactive-task")
        instance = deepcopy(f.instance_doc)
        instance["spec"]["task"] = f.task
        f.instance = f.save(instance, "interactive-instance")
        candidate = fixtures.document("Candidate", {"implementations": [{"task": f.task, "bindings": {
            "program": {"kind": "program", "decisions": ["choose"], "program": r.program, "options": None},
        }}]})
        f.candidate = f.save(candidate, "interactive-candidate")
        evaluation = deepcopy(f.evaluation_doc)
        evaluation["spec"].update(instances=[f.instance], participants={"participant": f.candidate},
            assignments=[{"participant": "participant", "instances": [f.instance]}])
        version = f.save(evaluation, "interactive-evaluation")
        runtime = fixtures.document("RuntimeSettings", {"backends": {"candidate": {"adapter": r.program, "config": None, "credentials": {}}},
                                                         "participants": {"participant": {"candidate": "candidate"}}})
        self.version, self.runtime = version, runtime
        f.run = "interactive-run"
        allocate_evaluation(self.store, version, runtime, run_id=f.run, at=1)
        admit_evaluation(self.store, f.run, resolution={}, at=2)
        f.procedure = read_evaluation(self.store, f.run)["procedure_run_id"]
        f.candidate_run = admit_candidate(self.store, f.run, "participant", f.candidate, f.task, resolutions={"program": {}}, at=3)["id"]
        r.open("interactive-connection", run=f.run)
        f.request = lambda **changes: {"submission_id": "interactive-measurement", "participant": "participant", "purpose": "final",
                                      "candidate_run_id": f.candidate_run, "instance": f.instance, "connection_id": "interactive-connection", **changes}
        self.measurement = f.running()
        proof = f.computation(self.measurement)
        self.measurement = bind_context_computation(self.store, self.measurement["measurement_id"], proof, coordinator_id="coordinator", at=11)
        self.actor = self.measurement["assignments"][0]["actor_run_id"]
        self.start = append_program_message(self.store, self.actor, "started", {
            "type": "program_started", "program_run_id": self.actor, "role": "candidate", "options": None}, at=11)
        self.join = append_program_message(self.store, self.actor, "measurement-started:" + self.measurement["measurement_id"], {
            "type": "measurement_started", "measurement_id": self.measurement["measurement_id"], "decisions": ["choose"], "context": None}, at=11)
        r.stream("interactive-sender", "interactive-connection")
        self.sequence = 0
        self.cursor = None
        self.target = {"measurement_id": self.measurement["measurement_id"], "role": "candidate", "decision": "choose"}

    def add_measurement(self, connection, *, run_id=None):
        f = self.f
        original = f.run, f.procedure, f.candidate_run, f.request
        if run_id is not None:
            allocate_evaluation(self.store, self.version, self.runtime, run_id=run_id, at=1)
            admit_evaluation(self.store, run_id, resolution={}, at=2)
        try:
            f.run = run_id or f.run
            f.procedure = read_evaluation(self.store, f.run)["procedure_run_id"]
            f.candidate_run = admit_candidate(self.store, f.run, "participant", f.candidate, f.task,
                                              resolutions={"program": {}}, at=3)["id"]
            f.fixture.open(connection, run=f.run)
            f.request = lambda **changes: {"submission_id": connection, "participant": "participant", "purpose": "final",
                                          "candidate_run_id": f.candidate_run, "instance": f.instance,
                                          "connection_id": connection, **changes}
            measurement = f.running()
            proof = f.computation(measurement)
            bind_context_computation(self.store, measurement["measurement_id"], proof, coordinator_id="coordinator", at=11)
            actor = measurement["assignments"][0]["actor_run_id"]
            append_program_message(self.store, actor, "started", {
                "type": "program_started", "program_run_id": actor, "role": "candidate", "options": None}, at=11)
            append_program_message(self.store, actor, "joined", {
                "type": "measurement_started", "measurement_id": measurement["measurement_id"], "decisions": ["choose"],
                "context": None}, at=11)
            return {"measurement_id": measurement["measurement_id"], "role": "candidate", "decision": "choose"}
        finally:
            f.run, f.procedure, f.candidate_run, f.request = original

    def record(self, payload, *, at=13, extra=False, system_time=None):
        self.sequence += 1
        envelopes = [{**message(self.sequence, sender="interactive-sender", payload=payload), "system_time": system_time}]
        if extra:
            self.sequence += 1
            envelopes.append(message(self.sequence, sender="interactive-sender"))
        journal = self.f.fixture.poll(envelopes, connection="interactive-connection", after=self.cursor,
                                      run=self.f.run, at=at-0.5)
        receipt = self.f.fixture.ingest(journal, at=at)
        self.cursor = receipt["cursor"]
        return receipt["record_ids"][0]

    def request(self, identity="r1", *, data=17, extra=False, at=13, system_time=None):
        record = self.record({"type": "operation_requested", "operation": "work", "request_id": identity, "data": data},
                             extra=extra, at=at, system_time=system_time)
        return ingest_system_request(self.store, record, coordinator_id="coordinator", at=at), record

    def assign(self, request_id="r1", *, revision=0, target="default", **kwargs):
        return assign_system_request(self.store, "system", request_id, revision, self.target if target == "default" else target,
                                     coordinator_id="coordinator", at=14, **kwargs)

    def handle(self, request_id="r1"):
        return current_reply_handle(self.store, "system", request_id)

    def resolve(self, handle, **changes):
        return read_reply_handle(self.store, handle, **{"actor_run_id": self.actor, "measurement_id": self.measurement["measurement_id"],
                                                        "decision": "choose", "operation": "work", **changes})

    def test_original_record_cut_is_not_poll_end_and_replay_does_not_reopen(self):
        request, record = self.request(extra=True)
        self.assertEqual(request["record_id"], record)
        self.assertEqual(request["eligible"], [self.target])
        self.assign()
        close = self.record({"type": "request_closed", "request_id": "r1", "reason": "answered"}, at=15)
        closed = ingest_system_request(self.store, close, coordinator_id="coordinator", at=15)
        self.assertEqual(closed["revision"], 2)
        self.assertEqual(ingest_system_request(self.store, record, coordinator_id="coordinator", at=0), closed)
        with database(self.store) as db:
            position = db.execute("SELECT position FROM evaluation_message_records WHERE record_id=?", (record,)).fetchone()[0]
            self.assertEqual(position, 1)
            self.assertEqual(db.execute("SELECT last_position FROM evaluation_systems").fetchone()[0], 3)

    def test_interleaved_requests_keep_original_data_and_opaque_handles(self):
        self.request("r1", data=17)
        self.request("r2", data=18)
        self.assign("r2")
        self.assign("r1")
        first, second = self.handle("r1"), self.handle("r2")
        self.assertNotEqual(first["handle"], second["handle"])
        self.assertEqual(self.resolve(first["handle"])["data"], 17)
        self.assertEqual(self.resolve(second["handle"])["data"], 18)
        for changes in ({"actor_run_id": "other"}, {"measurement_id": "other"}, {"decision": "other"}, {"operation": "other"}):
            with self.assertRaises(ReplyPermissionError) as caught:
                self.resolve(first["handle"], **changes)
            self.assertEqual(caught.exception.code, "forbidden")

    def test_same_request_id_new_record_conflicts_without_replacing_original(self):
        original, _ = self.request()
        with self.assertRaises(IdentityConflict) as caught:
            self.request(data=18)
        self.assertIsNotNone(caught.exception.issue_id)
        self.assertEqual(read_system_request(self.store, "system", "r1"), original)

    def test_closed_handle_retains_historical_request_for_original_map(self):
        self.request()
        self.assign()
        handle = self.handle()["handle"]
        close = self.record({"type": "request_closed", "request_id": "r1", "reason": "expired"}, at=15)
        ingest_system_request(self.store, close, coordinator_id="coordinator", at=15)
        with self.assertRaises(ReplyPermissionError) as caught:
            self.resolve(handle)
        self.assertEqual(caught.exception.code, "request_closed")
        self.assertEqual(self.resolve(handle, require_active=False)["data"], 17)
        self.assertIsNone(self.handle())
        self.assertEqual(list_system_requests(self.store, "interactive-connection")[0]["state"], "closed")

    def test_unconfirmed_or_active_transfer_rejected_without_revoking_handle(self):
        self.request()
        self.assign()
        original = self.handle()
        with self.assertRaises(UnsupportedTransfer):
            self.assign(revision=1, target=None)
        self.assertEqual(self.handle(), original)
        self.f.control(self.measurement, False, result=False)
        with self.assertRaises(UnsupportedTransfer):
            self.assign(revision=1, target=None)
        self.assertEqual(self.handle(), original)

    def test_confirmed_control_revocation_allows_unassignment(self):
        self.request()
        self.assign()
        original = self.handle()["handle"]
        self.f.confirm(self.f.control(self.measurement, False, reported=fixtures.boundary(1, 11, None)))
        result = self.assign(revision=1, target=None)
        self.assertEqual(result["revision"], 2)
        self.assertIsNone(result["target"])
        with self.assertRaises(ReplyPermissionError):
            self.resolve(original)
        self.assertEqual(self.resolve(original, require_active=False)["request_revision"], 1)

    def test_automatic_allocation_is_single_and_concurrent_cas_is_single(self):
        self.request()
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: auto_assign_system_request(self.store, "system", "r1", coordinator_id="coordinator", at=14), range(4)))
        self.assertTrue(all(item == results[0] for item in results))
        self.assertEqual(results[0]["revision"], 1)
        with self.assertRaises(IdentityConflict):
            self.assign()
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_reply_handles").fetchone()[0], 1)

    def test_service_receipt_survives_lost_reply_and_later_request_closure(self):
        self.request()
        journal = accept_request(self.store, channel="service", scope_id=self.f.procedure, actor_run_id=self.f.procedure,
            request_id="assign", method="assign_request", params={"connection_id": "interactive-connection", "request_id": "r1",
                "expected_revision": 0, "target": self.target}, at=13)
        original = self.assign(journal_id=journal["journal_id"])
        close = self.record({"type": "request_closed", "request_id": "r1", "reason": "withdrawn"}, at=15)
        ingest_system_request(self.store, close, coordinator_id="coordinator", at=15)
        self.assertEqual(self.assign(journal_id=journal["journal_id"]), original)
        self.assertIsNone(lookup_request(self.store, journal["journal_id"])["terminal"])
        with self.assertRaises(ValueError):
            save_request_progress(self.store, journal["journal_id"], {"system_request_assignment": {}})

    def test_procedure_only_sees_its_own_eligible_and_assigned_measurements(self):
        peer = self.add_measurement("peer-connection", run_id="peer-run")
        request, _ = self.request()
        self.assertCountEqual(request["eligible"], [self.target, peer])
        procedure = self.f.procedure
        coordinator = SimpleNamespace(store=self.store, run_id=self.f.run, environment_version=self.f.fixture.environment,
                                      coordinator_id="coordinator", poll=lambda _: None)
        service = InteractionProcedureServices(coordinator)

        def invoke(method, params, suffix):
            journal = accept_request(self.store, channel="service", scope_id=procedure, actor_run_id=procedure,
                                     request_id=method + suffix, method=method, params=params, at=14)
            return getattr(service, method)(self.store, journal["journal_id"], params)["value"]

        listing = {"connection_id": "interactive-connection"}
        self.assertEqual(invoke("list_requests", listing, "-initial")[0]["eligible"], [self.target])
        self.assertIsNone(auto_assign_system_request(self.store, "system", "r1", coordinator_id="coordinator",
                                                     evaluation_run_id=self.f.run, at=14)["target"])
        params = {**listing, "request_id": "r1", "expected_revision": 0, "target": self.target}
        assigned = invoke("assign_request", params, "-local")
        self.assertEqual(assigned["eligible"], [self.target])
        self.assertEqual(assigned["target"], self.target)
        self.request("foreign", at=16)
        assign_system_request(self.store, "system", "foreign", 0, peer, coordinator_id="coordinator", at=17)
        visible = invoke("list_requests", listing, "-assigned")
        self.assertEqual([row["request_id"] for row in visible], ["r1"])
        self.assertEqual(list_system_requests(self.store, "peer-connection", evaluation_run_id="peer-run")[0]["eligible"], [peer])

    def test_invalid_business_request_remains_raw_without_becoming_eligible(self):
        record = self.record({"type": "operation_requested", "operation": "work", "request_id": "bad", "data": "not integer"})
        with self.assertRaises(ValueError):
            ingest_system_request(self.store, record, coordinator_id="coordinator", at=13)
        with self.assertRaises(ValueError):
            read_system_request(self.store, "system", "bad")

    def test_bad_coordinator_and_clock_leave_no_request_or_handle(self):
        record = self.record({"type": "operation_requested", "operation": "work", "request_id": "r1", "data": 1})
        with self.assertRaises(IdentityConflict):
            ingest_system_request(self.store, record, coordinator_id="wrong", at=13)
        with self.assertRaises(ValueError):
            ingest_system_request(self.store, record, coordinator_id="coordinator", at=1)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_system_requests").fetchone()[0], 0)

    def test_terminal_method_cannot_gain_new_allocation_after_rejection(self):
        self.request()
        journal = accept_request(self.store, channel="service", scope_id=self.f.procedure, actor_run_id=self.f.procedure,
            request_id="rejected-assign", method="assign_request", params={"connection_id": "interactive-connection", "request_id": "r1",
                "expected_revision": 0, "target": self.target}, at=13)
        reconcile_request(self.store, journal["journal_id"], {"outcome": "rejected", "error": {"code": "forbidden", "message": "denied", "details": None}}, at=13.1)
        with self.assertRaises(ValueError):
            self.assign(journal_id=journal["journal_id"])
        self.assertIsNone(self.handle())

    def test_assignment_time_must_follow_its_original_service_acceptance(self):
        self.request()
        journal = accept_request(self.store, channel="service", scope_id=self.f.procedure, actor_run_id=self.f.procedure,
            request_id="future-assign", method="assign_request", params={"connection_id": "interactive-connection", "request_id": "r1",
                "expected_revision": 0, "target": self.target}, at=20)
        with self.assertRaises(ValueError):
            self.assign(journal_id=journal["journal_id"])
        self.assertIsNone(self.handle())

    def test_same_system_different_environment_cannot_close_original_request(self):
        original, _ = self.request()
        r = self.f.fixture
        other = r.save_environment("other-environment", config={"deployment": "other"})
        run = r.launch("other-environment-run", r.save_evaluation("other-evaluation", other))
        r.open("other-connection", run=run, environment=other, config={"deployment": "other"},
               description={**r.description, "configuration_schema": True})
        r.stream("other-sender", "other-connection")
        journal = r.poll([message(1, sender="other-sender", payload={"type": "request_closed", "request_id": "r1", "reason": "withdrawn"})],
                         connection="other-connection", run=run, environment=other, at=14)
        record = r.ingest(journal, at=15)["record_ids"][0]
        with self.assertRaises(ValueError):
            ingest_system_request(self.store, record, coordinator_id="coordinator", at=15)
        self.assertEqual(read_system_request(self.store, "system", "r1"), original)
