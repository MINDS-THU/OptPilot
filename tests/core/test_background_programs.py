"""BackgroundProgram lifecycle using real ledgers and explicit provider doubles."""

from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_evaluation_measurements as fixtures
from test_candidate_execution import ProviderDouble
from optpilot._candidate_delivery import authorized_program_input
from optpilot._candidate_execution import CandidateExecutionManager
from optpilot._evaluation_calls import admit_program_submission, read_call
from optpilot._evaluation_computations import admit_computation, computation_measurement_ids, finish_computation
from optpilot._evaluation_measurements import admit_measurement, read_measurement, request_measurement_close, start_measurement
from optpilot._evaluation_program_messages import append_program_message, read_program_messages, record_program_message
from optpilot._evaluation_requests import lookup_request, reconcile_request
from optpilot._evaluation_store import finite_time
from optpilot._experiment_store import database
from optpilot._interaction_coordinator import InteractionCoordinator
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, read_actor, read_evaluation


class BackgroundProviderDouble(ProviderDouble):
    def describe(self):
        return {**super().describe(), "backend_id": "trusted-background-provider"}

    def __init__(self, binding):
        super().__init__(binding)
        self.output_by_actor = {}

    def poll_output(self, submission_id, *, after_sequence, limit):
        data = self.jobs[submission_id]
        actor_id = data["start"]["payload"]["program_run_id"] if isinstance(data, dict) else None
        return deepcopy([value for value in self.output_by_actor.get(actor_id, ()) if value["sequence"] > after_sequence][:limit])


class BackgroundProgramTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.EvaluationMeasurementTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.store = self.f.store
        self.backend = BackgroundProviderDouble({"adapter": self.f.fixture.program, "config": None, "credentials": {}})
        self.candidate_backend = ProviderDouble({"adapter": self.f.fixture.program, "config": None, "credentials": {}})
        environment = self.f.fixture.save_environment("background-created-env", mode="create")
        instance = deepcopy(self.f.instance_doc)
        base = {"program": self.f.fixture.program, "options": None,
                "decision": deepcopy(self.f.task_doc["spec"]["decisions"]["choose"]),
                "context": {"project": self.f.function, "sources": {}, "schema": {"type": "integer"}}}
        instance["spec"]["background"]["programs"] = {"heat/~a": base, "pump": deepcopy(base)}
        self.f.instance = self.f.save(instance, "background-instance")
        evaluation = deepcopy(self.f.evaluation_doc)
        evaluation["spec"].update(instances=[self.f.instance], assignments=[{"participant": "participant", "instances": [self.f.instance]}],
                                  environments={"lab": environment})
        version = self.f.save(evaluation, "background-evaluation")
        runtime = fixtures.document("RuntimeSettings", {"backends": {}, "participants": {}})
        self.f.run = allocate_evaluation(self.store, version, runtime, run_id="background-evaluation", at=1)["id"]
        self.manager = CandidateExecutionManager(self.store, self.f.run, backend=self.candidate_backend,
                                                 background_backend=self.backend)
        admit_evaluation(self.store, self.f.run, resolution={"interaction": {"background_provider": self.manager.background_provider()}}, at=2)
        self.f.procedure = read_evaluation(self.store, self.f.run)["procedure_run_id"]
        self.f.candidate_run = admit_candidate(self.store, self.f.run, "participant", self.f.candidate, self.f.task, at=3)["id"]
        records = self.f.fixture
        records.environment = environment
        description = deepcopy(records.description)
        description["control_schema"] = {"type": ["integer", "null"]}
        records.open("background-connection", run=self.f.run, system="background-system", mode="create", description=description)
        records.stream("background-core", "background-connection")
        self.request = self.f.request(connection_id="background-connection", control={"background:heat/~a": 7, "background:pump": 8})
        self.journal = self.f.journal(self.request)
        resolutions = self.manager.background_resolutions(self.journal, self.f.instance)
        self.measurement = admit_measurement(self.store, service_journal_id=self.journal, coordinator_id="coordinator",
                                             background_resolutions=resolutions)["measurement_id"]
        self.assignments = self.read()["assignments"]
        self.backgrounds = {row["source_key"]: row["actor_run_id"] for row in self.assignments if row["source_key"].startswith("background:")}
        records.stream("background-adapter", "background-connection")
        host = SimpleNamespace(provider_id="test", deployment={}, session_metadata=lambda connection: {"sender_id": "background-adapter"})
        transport = SimpleNamespace(environment_version=environment, binding={"provider_id": "test", "deployment": {}})
        self.coordinator = InteractionCoordinator(self.store, self.f.run, environment_version=environment,
            coordinator_id="coordinator", host=host, transport=transport, function_backend=None, candidates=self.manager)
        self.coordinator.poll = lambda connection: fixtures.boundary(0, finite_time(), None)
        self.coordinator.core_sender = lambda connection: "background-core"
        self.coordinator.dispatch = self.dispatch
        self.coordinator.function = self.function
        self.coordinator._binding = lambda *args: None  # The fixture does not exercise Candidate ValueBinding.
        self.fail_context = False
        self.denied = False
        self.controls = []

    def dispatch(self, journal_id):
        row = lookup_request(self.store, journal_id)
        if row["method"] == "set_access" and row["terminal"] is None:
            params = row["params"]
            self.controls.append(params)
            reconcile_request(self.store, journal_id, {"outcome": "ok", "value": {
                "assignment_id": params["assignment_id"], "revision": params["expected_revision"] + 1,
                "active": params["active"], "boundary": self.coordinator.poll(params["connection_id"]),
            }})
        return lookup_request(self.store, journal_id)

    def function(self, *, cause, purpose, owner, pointer, input_factory, journal_id=None, source_measurement_id=None):
        with database(self.store) as db:
            old = db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                             (self.f.run, cause)).fetchone()
        if old is not None:
            from optpilot._evaluation_computations import read_computation

            return read_computation(self.store, old[0])
        value = input_factory()
        row = admit_computation(self.store, self.f.run, purpose=purpose, owner_version=owner, function_pointer=pointer,
            cause_key=cause, input=value, resolution={}, cause_journal_id=journal_id, source_measurement_id=source_measurement_id)
        if purpose == "background_context":
            output = 7 if "heat" in pointer else "invalid" if self.fail_context else 8
        elif purpose == "call_permissions":
            self.assertEqual(value["principal"], {"role": "background", "run_id": self.backgrounds["background:heat/~a"],
                                                  "participant": "participant", "measurement_id": self.measurement})
            output = not self.denied
        else:
            output = None if purpose == "context" else True
        return finish_computation(self.store, row["computation_id"], output=output)

    def read(self):
        return read_measurement(self.store, self.measurement)

    def advance(self):
        return self.coordinator.advance(self.measurement)

    def notices(self, actor_id):
        return [row["envelope"]["payload"] for row in read_program_messages(self.store, actor_id, direction="outbound")]

    def output(self, actor_id, decision="background", measurement_id=None, submission="start"):
        page = self.backend.output_by_actor.setdefault(actor_id, [])
        page.append({"message_id": submission, "sequence": len(page) + 1, "payload": {
            "type": "submit_value", "submission_id": submission, "measurement_id": measurement_id or self.measurement,
            "decision": decision, "operation": "work", "value": 4,
        }})

    def test_exact_contexts_start_before_measurement_and_clean_shutdown_after_revocation(self):
        earlier = self.coordinator.poll(self.request["connection_id"])
        self.assertEqual(self.advance()["status"], "preparing")
        for key, context in (("background:heat/~a", 7), ("background:pump", 8)):
            actor_id = self.backgrounds[key]
            actor = read_actor(self.store, actor_id)
            self.assertIsNone(actor["candidate_run_id"])
            self.assertEqual(self.notices(actor_id), [
                {"type": "program_started", "program_run_id": actor_id, "options": None, "role": "background"},
                {"type": "background_started", "measurement_id": self.measurement, "context": context}])
        self.assertEqual([item["control"] for item in self.controls], [7, 8])
        with self.assertRaisesRegex(ValueError, "cannot precede BackgroundProgram activation"):
            start_measurement(self.store, self.measurement, boundary=earlier, coordinator_id="coordinator")
        self.assertEqual(self.advance()["status"], "running")
        with database(self.store) as db:
            context_ids = [row[0] for row in db.execute("SELECT computation_id FROM evaluation_computations WHERE purpose='background_context'")]
        self.assertEqual(len(context_ids), 2)
        for identity in context_ids:
            self.assertEqual(computation_measurement_ids(self.store, identity), [self.measurement])

        actor = self.backgrounds["background:heat/~a"]
        request_measurement_close(self.store, self.measurement, "procedure", coordinator_id="coordinator")
        self.assertIsNone(authorized_program_input(self.store, actor, "background-started:" + self.measurement))
        with self.assertRaisesRegex(ValueError, "confirmed control hand-off"):
            append_program_message(self.store, actor, "background-ended:" + self.measurement,
                                   {"type": "background_ended", "measurement_id": self.measurement})
        finished = self.advance()
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(len(finished["execution_use"]), 2)
        self.assertTrue(all("end" in use for use in finished["execution_use"]))
        self.assertTrue(all(item["pending_journal_id"] is None and not item["active"] for item in finished["assignments"]))
        self.assertEqual([item["type"] for item in self.notices(actor)], ["program_started", "background_started", "background_ended"])
        self.assertEqual(self.advance(), finished)
        self.assertEqual(len(self.backend.jobs), 2)
        self.assertEqual(self.candidate_backend.submissions, 0)

    def test_failed_second_context_starts_no_program_and_clears_preparation(self):
        self.fail_context = True
        self.assertEqual(self.advance()["status"], "closing")
        self.assertEqual(self.controls, [])
        self.assertEqual(self.backend.submissions, 0)
        finished = self.advance()
        self.assertEqual(finished["status"], "failed")
        self.assertIsNone(finished["start"])
        self.assertIsNone(finished["end"])
        self.assertEqual(finished["execution_use"], [])
        for identity in self.backgrounds.values():
            self.assertEqual(self.notices(identity), [])
            self.assertEqual(read_actor(self.store, identity)["state"]["status"], "cancelled")

    def test_proactive_permission_identity_and_cross_measurement_rejection(self):
        self.assertEqual(self.advance()["status"], "preparing")
        actor = self.backgrounds["background:heat/~a"]
        self.output(actor, measurement_id="another", submission="wrong-measurement")
        self.output(actor, submission="valid")
        self.denied = True
        self.coordinator.receive(actor)
        with database(self.store) as db:
            calls = [row[0] for row in db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=?", (actor,))]
        self.assertEqual(len(calls), 1)
        call = read_call(self.store, calls[0])
        self.assertEqual(call["state"]["status"], "rejected")
        self.assertIsNone(call["adapter_journal_id"])
        self.assertTrue(self.coordinator.feedback(calls[0]))
        kinds = [item["type"] for item in self.notices(actor)]
        self.assertEqual(kinds, ["program_started", "background_started", "interface_error", "submission_received", "call_feedback"])

    def test_replayed_measurement_recovers_without_rechecking_offline_provider(self):
        retry = self.f.journal(self.request)
        self.backend.ready = False
        self.assertEqual(self.manager.background_resolutions(retry, self.f.instance), {})
        replay = admit_measurement(self.store, service_journal_id=retry, coordinator_id="coordinator")
        self.assertEqual(replay["measurement_id"], self.measurement)
        self.assertEqual(replay["assignments"], self.assignments)

    def test_prejoin_output_cannot_gain_authority_on_recovery(self):
        actor = self.backgrounds["background:heat/~a"]
        self.output(actor, submission="prejoin")
        message = self.backend.output_by_actor[actor][0]
        record_program_message(self.store, actor, "inbound", message)
        with patch.object(self.coordinator, "receive"):
            self.assertEqual(self.advance()["status"], "preparing")

        rejected = admit_program_submission(self.store, actor, message["message_id"], coordinator_id="coordinator")
        self.assertEqual(rejected["state"]["status"], "rejected")
        self.assertIn("before", rejected["state"]["error"]["message"])
        self.assertIsNone(rejected["adapter_journal_id"])
