"""Generator publication and finish provenance reach organizer report rows."""

from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from optpilot._candidate_artifact_capture import artifact_path
from optpilot._evaluation_candidate_selection import _candidate_origin, _has_candidate_selection, select_candidate
from optpilot._evaluation_lifecycle import begin_candidate_close
from optpilot._evaluation_measurements import MeasurementRejected, admit_measurement
from optpilot._evaluation_records import register_connection
from optpilot._evaluation_requests import _read_request, accept_request, reconcile_request
from optpilot._evaluation_results import trigger_report
from optpilot._evaluation_store import get_run
from optpilot._evaluation_trials import trial_service_resolution
from optpilot._experiment_store import database, encode, transaction
from optpilot._generator_services import GeneratorTrialGateway
from optpilot._interaction_services import InteractionProcedureServices
from optpilot._procedure_contract import closed
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation, read_actor
from optpilot.procedure_services import ProcedureService, ProcedureServiceGateway, procedure_service_resolution
from optpilot.sdk.protocol import error_result

import test_evaluation_trial_submissions as fixtures
from test_function_runtime import raw_output


def selection_handler(store, journal_id, _params):
    try:
        selection = select_candidate(store, journal_id)
    except ValueError:
        return error_result("rejected", "selection_rejected", "Candidate selection was rejected.")
    return {"outcome": "ok", "value": selection["selection_id"]}


class GeneratorCandidateSelectionTest(unittest.TestCase):
    setUp = fixtures.EvaluationTrialSubmissionTest.setUp
    save = fixtures.EvaluationTrialSubmissionTest.save
    frame = fixtures.EvaluationTrialSubmissionTest.frame

    def launch(self, run_id, *_limits):
        evaluation = deepcopy(self.evaluation_doc)
        evaluation["spec"]["assignments"] = [{"participant": name, "instances": [self.instance]}
                                                for name in ("search", "other", "direct")]
        self.task = self.instance_doc["spec"]["task"]
        interface = read_definition(self.store, self.task)["document"]["spec"]["environment_interface"]
        environment = {"$schema": evaluation["$schema"], "kind": "Environment", "spec": {
            "environment_interface": interface, "implementation": evaluation["spec"]["procedure"],
            "mode": "create", "config": None, "backends": {},
        }}
        self.environment = self.save(environment, run_id + "-environment")
        evaluation["spec"]["environments"] = {"lab": self.environment}
        version = self.save(evaluation, run_id + "-definition")
        schemas = closed({"participant": {"type": "string"}, "candidate": {"type": "string"},
                          "evidence": {"type": "array", "items": {"type": "string"}}})
        coordinator = SimpleNamespace(store=self.store, run_id=run_id, evaluation_version=version,
                                      environment_version=self.environment)
        definitions = InteractionProcedureServices(coordinator).definitions()
        services = {"select_candidate": ProcedureService(schemas, {"type": "string"}, selection_handler),
                    "read_definition": definitions["read_definition"]}
        procedure = procedure_service_resolution(self.store, services, evaluation_version=version, permission_backend=self.backend)
        generator = trial_service_resolution(self.store, evaluation_version=version, permission_backend=self.backend)
        allocate_evaluation(self.store, version, self.runtime, run_id=run_id, at=1)
        admit_evaluation(self.store, run_id, resolution={"generator_trial_service": generator, "procedure_services": procedure},
                         procedure_run_id=run_id + "-procedure", at=2)
        with database(self.store) as db, transaction(db):
            db.executemany("""INSERT INTO evaluation_actors
                (run_id,evaluation_run_id,role,managed,participant,definition_version,definition_pointer,
                 options_json,resolution_json,admitted_at) VALUES (?,?,'generator',0,?,?,'/spec/program',?,'{}',3)""",
                [(run_id + "-" + name, run_id, name, self.generator, encode(self.options)) for name in ("search", "other")])
        self.procedure = ProcedureServiceGateway(self.store, run_id, services, self.backend)
        self.generators = GeneratorTrialGateway(self.store, run_id, permission_backend=self.backend)
        self.run_id = run_id

    def dispatch(self, identity, method, params, participant="search"):
        return self.generators.dispatch(self.run_id + "-" + participant, {"id": identity, "method": method, "params": params})

    def select(self, identity, candidate, *, participant="search", evidence=()):
        return self.procedure.dispatch(self.run_id + "-procedure", {"id": identity, "method": "select_candidate",
            "params": {"participant": participant, "candidate": candidate, "evidence": list(evidence)}})

    def candidate_spec(self):
        return read_definition(self.store, self.candidate)["document"]["spec"]

    def origin(self, candidate, participant="search"):
        with database(self.store) as db:
            return _candidate_origin(db, get_run(db, self.run_id), participant, candidate)

    def test_publish_accept_trial_finish_and_organizer_selection_preserve_original_id(self):
        initial = trigger_report(self.store, self.run_id)
        self.assertEqual([row["candidates"] for row in initial["rows"]], [[], [], [self.candidate]])
        base = self.candidate_spec()
        published = self.dispatch("publish", "publish_candidate", {"candidate": base})
        self.assertEqual(published["outcome"], "ok", published)
        candidate = published["value"]
        self.assertEqual(read_definition(self.store, candidate)["document"]["spec"], base)
        self.assertEqual(self.dispatch("publish", "publish_candidate", {"candidate": base}), published)
        self.assertEqual(self.dispatch("publish-again", "publish_candidate", {"candidate": base}), published)
        self.assertEqual(self.origin(candidate)["kind"], "publication")
        self.assertIsNone(self.origin(candidate, "other"))
        self.assertEqual(self.select("other-select", candidate, participant="other")["outcome"], "rejected")
        self.assertEqual(self.select("missing-record", candidate, evidence=["unknown-measurement"])["outcome"], "rejected")
        self.assertEqual(self.dispatch("borrowed", "finish", {"candidates": [candidate]}, "other")["outcome"], "rejected")
        self.assertEqual(self.dispatch("unpublished", "finish", {"candidates": [self.invisible]})["outcome"], "rejected")
        self.assertEqual(self.dispatch("duplicate-list", "finish", {"candidates": [candidate, candidate]})["outcome"], "rejected")
        trial = self.frame("trial", "trial-submission", candidate=candidate)
        self.assertEqual(self.dispatch("other-trial", "submit_trial", trial["params"], "other")["outcome"], "rejected")
        self.assertEqual(self.dispatch("trial", "submit_trial", trial["params"])["value"]["status"], "accepted")
        accepted_seed = self.frame("seed", "seed-trial")
        self.assertEqual(self.dispatch("seed", "submit_trial", accepted_seed["params"])["outcome"], "ok")
        self.assertEqual(self.origin(self.candidate)["kind"], "trial")
        finish = {"candidates": [candidate, self.candidate]}
        self.assertEqual(self.dispatch("finish", "finish", finish), {"outcome": "ok", "value": None})
        self.assertEqual(read_actor(self.store, self.run_id + "-search")["finished_candidates"], finish["candidates"])
        self.assertEqual(self.origin(candidate)["kind"], "finish")
        self.assertEqual(self.dispatch("finish-again", "finish", finish)["outcome"], "ok")
        self.assertEqual(self.dispatch("replace-finish", "finish", {"candidates": []})["outcome"], "rejected")
        self.assertEqual(self.dispatch("publish-after", "publish_candidate", {"candidate": base})["outcome"], "rejected")
        self.assertEqual(self.dispatch("trial-after", "submit_trial", self.frame("unused", "s2")["params"])["outcome"], "rejected")
        self.assertEqual(self.dispatch("existing-trial", "get_trial", {"submission_id": "trial-submission"})["value"]["status"], "accepted")
        self.assertEqual(trigger_report(self.store, self.run_id), initial)

        first = self.select("select", candidate)
        self.assertEqual(first["outcome"], "ok", first)
        self.assertEqual(self.select("select", candidate), first)
        self.assertEqual(self.select("select-again", candidate)["value"], first["value"])
        self.assertEqual(self.select("select-seed", self.candidate)["outcome"], "ok")
        selected = trigger_report(self.store, self.run_id)
        self.assertEqual([row["candidates"] for row in selected["rows"]], [[candidate, self.candidate], [], [self.candidate]])
        with database(self.store) as db:
            count, = db.execute("SELECT COUNT(*) FROM evaluation_candidate_selections").fetchone()
            self.assertEqual(count, 2)
            self.assertTrue(_has_candidate_selection(db, self.run_id, "search", candidate))
            self.assertFalse(_has_candidate_selection(db, self.run_id, "other", candidate))

    def test_generated_trial_measurement_and_independent_final_measurement(self):
        publication = self.dispatch("publish", "publish_candidate", {"candidate": self.candidate_spec()})
        self.assertEqual(publication["outcome"], "ok", publication)
        candidate = publication["value"]
        trial = self.frame("trial", "subject", candidate=candidate)
        self.assertEqual(self.dispatch("trial", "submit_trial", trial["params"])["outcome"], "ok")
        trial_run = admit_candidate(self.store, self.run_id, "search", candidate, self.task)
        other_publication = self.dispatch("publish", "publish_candidate", {"candidate": self.candidate_spec()}, "other")
        other_run = admit_candidate(self.store, self.run_id, "other", other_publication["value"], self.task)
        variant = self.candidate_spec()
        variant["implementations"][0]["bindings"]["with/~slash"]["value"] = 2
        variant = self.dispatch("variant", "publish_candidate", {"candidate": variant})["value"]
        variant_run = admit_candidate(self.store, self.run_id, "search", variant, self.task)
        with self.assertRaisesRegex(ValueError, "no recorded source"):
            admit_candidate(self.store, self.run_id, "other", candidate, self.task)
        opening = accept_request(self.store, channel="adapter", scope_id="", evaluation_run_id=self.run_id,
                                 environment_version=self.environment, request_id="open", method="open",
                                 params={"mode": "create", "config": None, "initial": None, "events": []})
        timestamp = opening["accepted_at"]
        reconcile_request(self.store, opening["journal_id"], {"outcome": "ok", "value": {
            "system_id": "system", "connection_id": "connection", "coordinator_id": "coordinator",
            "clock_mode": "external", "boundary": {"position": 0, "wall_time": timestamp, "system_time": 0},
        }})
        register_connection(self.store, open_journal_id=opening["journal_id"], resolution={}, adapter_description={
            "configuration_schema": True, "initialization_schema": True, "control_schema": True,
            "open_modes": ["create"], "cancel_call": False, "extensions": {},
        })

        def measure(identity, **changes):
            request = {"submission_id": identity, "participant": "search", "purpose": "trial", "trial_submission_id": "subject",
                       "candidate_run_id": trial_run["id"], "instance": self.instance, "connection_id": "connection", **changes}
            if request["purpose"] != "trial":
                request.pop("trial_submission_id")
            procedure = self.run_id + "-procedure"
            journal = accept_request(self.store, channel="service", scope_id=procedure, actor_run_id=procedure,
                                     request_id=identity, method="measure", params={"request": request})
            return admit_measurement(self.store, service_journal_id=journal["journal_id"], coordinator_id="coordinator")

        for identity, changes in (("wrong-submission", {"trial_submission_id": "missing"}),
                                  ("wrong-participant", {"participant": "other", "candidate_run_id": other_run["id"]}),
                                  ("wrong-candidate", {"candidate_run_id": variant_run["id"]}),
                                  ("wrong-instance", {"instance": self.ungranted})):
            with self.subTest(identity=identity), self.assertRaisesRegex(MeasurementRejected, "admitted TrialRequest"):
                measure(identity, **changes)
        training = measure("training-measurement")
        self.assertEqual(training["trial_submission_id"], "subject")
        self.assertEqual(training["candidate_run_id"], trial_run["id"])
        self.assertTrue(self.dispatch("cancel", "cancel_trial", {"submission_id": "subject"})["value"]["accepted"])
        with self.assertRaisesRegex(MeasurementRejected, "no longer accepts"):
            measure("cancelled-trial")
        begin_candidate_close(self.store, variant_run["id"])
        with self.assertRaisesRegex(ValueError, "closing or closed"):
            measure("closing-candidate", candidate_run_id=variant_run["id"])
        with self.assertRaisesRegex(MeasurementRejected, "organizer's selection"):
            measure("premature-final", purpose="final")
        self.assertEqual(self.dispatch("finish", "finish", {"candidates": [candidate]})["outcome"], "ok")
        with self.assertRaisesRegex(MeasurementRejected, "organizer's selection"):
            measure("unselected-final", purpose="final")
        selection = self.select("selected-for-final", candidate, evidence=[training["measurement_id"]])
        self.assertEqual(selection["outcome"], "ok", selection)
        original_evidence = self.select("selected-again", candidate)
        self.assertEqual(original_evidence["value"], selection["value"])
        final_run = admit_candidate(self.store, self.run_id, "search", candidate, self.task)
        final = measure("independent-final", purpose="final", candidate_run_id=final_run["id"])
        self.assertNotEqual(final["candidate_run_id"], training["candidate_run_id"])
        self.assertIsNone(final["trial_submission_id"])
        report = trigger_report(self.store, self.run_id)
        self.assertEqual(report["rows"][0]["measurement_ids"], [final["measurement_id"]])
        with database(self.store) as db:
            selected = db.execute("SELECT service_journal_id FROM evaluation_candidate_selections WHERE selection_id=?",
                                  (selection["value"],)).fetchone()
            self.assertEqual(_read_request(db, selected["service_journal_id"])["params"]["evidence"], [training["measurement_id"]])

    def test_publish_requires_generator_grants_for_fixed_resources(self):
        private = self.root / "private-program"
        private.mkdir()
        (private / "entry.py").write_text("pass\n")
        hidden = freeze_directory(self.store, private)
        candidate = self.candidate_spec()
        bindings = candidate["implementations"][0]["bindings"]
        bindings["with/~slash"] = {"kind": "program", "decisions": ["x"], "options": None,
            "program": {**self.function, "source": hidden, "options_schema": {"type": "null"}}}
        rejected = self.dispatch("outside-resource-grant", "publish_candidate", {"candidate": candidate})
        self.assertEqual(rejected["outcome"], "rejected")
        bindings["with/~slash"]["program"]["source"] = self.function["source"]
        accepted = self.dispatch("fixed-resource-grant", "publish_candidate", {"candidate": candidate})
        self.assertEqual(accepted["outcome"], "ok", accepted)
        self.assertEqual(read_definition(self.store, accepted["value"])["document"]["spec"], candidate)

    def test_saved_artifact_grants_only_authorized_generator_publication(self):
        private = self.root / "generated-program"
        private.mkdir()
        (private / "entry.py").write_text("pass\n")
        resource = freeze_directory(self.store, private)
        artifact_capture = Mock(return_value={"ref": resource})
        self.generators.artifact_capture = artifact_capture
        params = {"path": "/work/generated-program"}
        self.backend.output = raw_output("false")
        denied = self.dispatch("denied", "save_artifact", params)
        self.assertEqual(denied["error"]["code"], "permission_denied")
        artifact_capture.assert_not_called()
        self.backend.output = raw_output("true")
        saved = self.dispatch("save", "save_artifact", params)
        self.assertEqual(saved, {"outcome": "ok", "value": resource})
        self.assertEqual(self.dispatch("save", "save_artifact", params), saved)
        with database(self.store) as db:
            identity = db.execute("SELECT journal_id FROM evaluation_requests WHERE request_id='save'").fetchone()[0]
        artifact_capture.assert_called_once_with("evaluation-search", request_id="save", journal_id=identity, path=params["path"])
        candidate = self.candidate_spec()
        candidate["implementations"][0]["bindings"]["with/~slash"] = {"kind": "program", "decisions": ["x"], "options": None,
            "program": {**self.function, "source": resource, "options_schema": {"type": "null"}}}
        self.assertEqual(self.dispatch("publish", "publish_candidate", {"candidate": candidate})["outcome"], "ok")
        self.assertEqual(self.dispatch("publish", "publish_candidate", {"candidate": candidate}, "other")["outcome"], "rejected")

    def test_artifact_read_requires_declared_or_caller_owned_grant_and_permission(self):
        private = self.root / "generator-private"
        private.mkdir()
        (private / "asset").write_text("data")
        resource = freeze_directory(self.store, private)
        staged = Mock(side_effect=lambda _actor, *, request_id, journal_id, ref: {"path": str(artifact_path(ref))})
        self.generators.artifact_stage = staged
        self.generators.artifact_capture = Mock(return_value={"ref": resource})
        fixed = {"ref": self.function["source"]}
        self.backend.output = raw_output("false")
        self.assertEqual(self.dispatch("denied", "read_artifact", fixed)["error"]["code"], "permission_denied")
        self.backend.output = raw_output("true")
        self.assertEqual(self.dispatch("outside", "read_artifact", {"ref": resource})["error"]["code"], "artifact_unavailable")
        staged.assert_not_called()
        self.assertEqual(self.dispatch("fixed", "read_artifact", fixed)["value"], {"path": str(artifact_path(fixed["ref"]))})
        self.assertEqual(self.dispatch("save-private", "save_artifact", {"path": "/work/asset"})["outcome"], "ok")
        original = self.dispatch("owned", "read_artifact", {"ref": resource})
        self.assertEqual(original, {"outcome": "ok", "value": {"path": str(artifact_path(resource))}})
        self.assertEqual(self.dispatch("owned", "read_artifact", {"ref": resource}), original)
        self.assertEqual(self.dispatch("outside", "read_artifact", {"ref": resource}, "other")["error"]["code"], "artifact_unavailable")
        self.assertEqual(staged.call_count, 2)

    def test_procedure_read_definition_requires_generated_candidate_from_its_evaluation(self):
        publication = self.dispatch("publish", "publish_candidate", {"candidate": self.candidate_spec()})
        self.assertEqual(publication["outcome"], "ok", publication)

        def read(identity, reference):
            return self.procedure.dispatch(self.run_id + "-procedure", {"id": identity, "method": "read_definition",
                "params": {"ref": reference}})

        accessible = read("generated", publication["value"])
        self.assertEqual(accessible, {"id": "generated", "outcome": "ok", "value": self.candidate_spec()})
        self.assertEqual(read("generated", publication["value"]), accessible)
        self.assertEqual(read("fixed", self.task)["outcome"], "ok")
        self.assertEqual(read("unavailable", self.invisible)["error"]["code"], "definition_unavailable")
        self.launch("separate-evaluation")
        self.assertEqual(read("foreign", publication["value"])["error"]["code"], "definition_unavailable")

    def test_empty_finish_is_explicit_and_procedure_dispatch_cannot_be_forged(self):
        actor = read_actor(self.store, self.run_id + "-search")
        self.assertIsNone(actor["finished_candidates"])
        self.assertEqual(self.dispatch("empty", "finish", {"candidates": []})["outcome"], "ok")
        self.assertEqual(read_actor(self.store, actor["run_id"])["finished_candidates"], [])
        report = trigger_report(self.store, self.run_id)
        self.assertEqual(report["rows"][0]["candidates"], [])
        procedure = self.run_id + "-procedure"
        journal = accept_request(self.store, channel="service", scope_id=procedure, actor_run_id=procedure,
                                 request_id="forged", method="select_candidate",
                                 params={"participant": "direct", "candidate": self.candidate, "evidence": []})
        with self.assertRaisesRegex(ValueError, "authorized procedure dispatch"):
            select_candidate(self.store, journal["journal_id"])


if __name__ == "__main__":
    unittest.main()
