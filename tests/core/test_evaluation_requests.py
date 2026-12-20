"""Durable request identity, reconciliation and transactional conflict evidence."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot._evaluation_requests import (
    accept_request,
    lookup_request,
    reconcile_request,
    save_request_progress,
    validate_method_result,
)
from optpilot._evaluation_store import IdentityConflict, put_json, read_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_queries import request_page


def result_error(outcome="unconfirmed", code="adapter.custom_pending", **kwargs):
    return {"outcome": outcome, "error": {"code": code, "message": "", "details": None}, **kwargs}


class EvaluationRequestsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "fixture.txt").write_text("Declarations only; no executable is invoked.\n")
        directory = freeze_directory(self.store, source)
        self.program = {"source": directory, "command": ["never-execute"], "options_schema": True}
        self.function = {"source": directory, "command": ["never-execute"]}
        self.interface = self.save("interface", "EnvironmentInterface", {"operations": {}, "events": {}})
        environment = {"environment_interface": self.interface, "implementation": self.program,
                       "mode": "connect", "config": None, "backends": {}}
        self.environment = self.save("environment", "Environment", environment)
        self.other_environment = self.save("other-environment", "Environment", environment)
        evaluation_spec = {
            "instances": [], "participants": {}, "assignments": [], "procedure": self.program,
            "procedure_options": None, "environments": {"main": self.environment},
            "permissions": self.function, "trials": {}, "budget": {"limits": []}, "report": {},
        }
        self.evaluation = self.save("evaluation", "Evaluation", evaluation_spec)
        self.other_evaluation = self.save("other-evaluation", "Evaluation", evaluation_spec)
        # These fixtures exercise request bindings independently of admission.
        # Actual actor admission and definition-pointer checks have their own tests.
        with database(self.store) as db, transaction(db):
            for run_id, evaluation_version in (
                ("evaluation-one", self.evaluation), ("evaluation-two", self.evaluation),
                ("evaluation-other", self.other_evaluation),
            ):
                db.execute("""INSERT INTO evaluation_runs
                    (id,evaluation_version,runtime_json,resolution_json,allocated_at,admitted_at)
                    VALUES (?,?,'{}','{}',1,2)""", (run_id, evaluation_version))
            for actor, role, managed, owner in (
                ("procedure-one", "procedure", 0, "evaluation-one"),
                ("procedure-two", "procedure", 0, "evaluation-two"),
                ("generator-one", "generator", 0, "evaluation-one"),
                ("candidate-one", "candidate", 0, "evaluation-one"),
                ("background-one", "background", 0, "evaluation-one"),
                ("managed-one", "candidate", 1, "evaluation-one"),
            ):
                db.execute("""INSERT INTO evaluation_actors
                    (run_id,evaluation_run_id,role,managed,definition_version,definition_pointer,
                     resolution_json,admitted_at) VALUES (?,?,?,?,?,'/procedure','{}',2)""",
                           (actor, owner, role, managed, self.evaluation))

    def save(self, artifact_id, kind, spec):
        return register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec},
                                   artifact_id=artifact_id)["ref"]

    def service(self, request_id="service-id", **kwargs):
        values = dict(channel="service", scope_id="procedure-one", actor_run_id="procedure-one",
                      request_id=request_id, method="score", params={"measurement_ids": []}, at=3)
        values.update(kwargs)
        return accept_request(self.store, **values)

    def test_request_page_can_bind_run_to_exact_fixed_evaluation(self):
        self.service(request_id="visible")
        visible = request_page(
            self.store, "evaluation-one", evaluation_version=self.evaluation,
        )
        self.assertEqual([item["request_id"] for item in visible["requests"]], ["visible"])
        with self.assertRaisesRegex(ValueError, "Unknown Evaluation run"):
            request_page(
                self.store, "evaluation-other", evaluation_version=self.evaluation,
            )
        self.assertEqual(
            request_page(self.store, "evaluation-other", evaluation_version=self.other_evaluation)["requests"],
            [],
        )

    def adapter(self, request_id="adapter-global-id", **kwargs):
        values = dict(channel="adapter", scope_id="", request_id=request_id, method="describe",
                      params=None, environment_version=self.environment, at=4)
        values.update(kwargs)
        return accept_request(self.store, **values)

    def issue(self, error):
        self.assertIsNotNone(error.issue_id)
        with database(self.store) as db:
            row = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (error.issue_id,)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["kind"], "identity_conflict")
            return read_json(db, row["evidence_blob"])

    def counts(self):
        with database(self.store) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("evaluation_requests", "evaluation_evidence_issues", "blobs"))

    def connection(self, connection_id="connection-one", owner="evaluation-one"):
        opened = self.adapter("open-" + connection_id, evaluation_run_id=owner, method="open", params={})
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT OR IGNORE INTO evaluation_systems
                (system_id,coordinator_id,clock_mode,boundary_json,first_seen_at)
                VALUES ('system-one','coordinator','external','{}',4)""")
            db.execute("""INSERT INTO evaluation_connections
                (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,initial_blob,
                 events_json,adapter_description_json,resolution_json,session_json,opened_at)
                VALUES (?,?,?,'system-one',?,?,'[]','{}','{}','{}',5)""",
                       (connection_id, owner, self.environment, opened["journal_id"], put_json(db, None)))
        return connection_id

    def test_canonical_retry_reopen_and_detached_return_values(self):
        params = {"b": [2], "a": {"nested": 1}}
        first = self.service(params=params)
        params["b"].append(99)
        retry = self.service(params={"a": {"nested": 1}, "b": [2]}, at=50)
        self.assertEqual(first, retry)
        self.assertEqual(first["evaluation_run_id"], "evaluation-one")
        self.assertEqual(first["accepted_at"], 3)
        self.assertIsNone(first["terminal"])
        retry["params"]["b"].append(10)
        self.assertEqual(lookup_request(self.store, first["journal_id"]), first)
        self.assertEqual(self.counts()[:2], (1, 0))

    def test_admitted_procedure_uses_public_launch_identity(self):
        from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation

        runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings",
                   "spec": {"backends": {}, "participants": {}}}
        run = allocate_evaluation(self.store, self.evaluation, runtime, run_id="launch-api", at=1)
        run = admit_evaluation(self.store, run["id"], resolution={}, at=2)
        request = self.service(scope_id=run["procedure_run_id"], actor_run_id=run["procedure_run_id"])
        self.assertEqual(request["evaluation_run_id"], run["id"])
        self.assertEqual(self.service(scope_id=run["procedure_run_id"], actor_run_id=run["procedure_run_id"]), request)

    def test_concurrent_duplicates_have_one_durable_identity(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            records = list(pool.map(lambda i: self.service(at=10 + i), range(12)))
        self.assertTrue(all(record == records[0] for record in records))
        self.assertEqual(self.counts()[:2], (1, 0))

    def test_concurrent_conflicting_intents_keep_one_winner(self):
        def accept(index):
            try:
                return self.service(params={"index": index})
            except IdentityConflict as error:
                return error

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(accept, range(4)))
        successes = [result for result in results if isinstance(result, dict)]
        conflicts = [result for result in results if isinstance(result, IdentityConflict)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 3)
        self.assertEqual(lookup_request(self.store, successes[0]["journal_id"]), successes[0])
        for conflict in conflicts:
            self.issue(conflict)

    def test_conflicting_parameters_commit_evidence_without_overwriting(self):
        original = self.service()
        with self.assertRaises(IdentityConflict) as caught:
            self.service(params={"measurement_ids": ["new"]})
        evidence = self.issue(caught.exception)
        self.assertEqual(evidence["original"]["params"], original["params"])
        self.assertEqual(evidence["attempted"]["params"], {"measurement_ids": ["new"]})
        self.assertEqual(lookup_request(self.store, original["journal_id"]), original)

    def test_canonical_content_compares_numbers_without_python_equality_coercion(self):
        original = self.service(params={"value": 1})
        with self.assertRaises(IdentityConflict):
            self.service(params={"value": 1.0})
        journal = original["journal_id"]
        reconcile_request(self.store, journal, {"outcome": "ok", "value": 1})
        with self.assertRaises(IdentityConflict):
            reconcile_request(self.store, journal, {"outcome": "ok", "value": True})

    def test_binding_and_method_changes_are_identity_conflicts(self):
        original = self.service()
        for changes in ({"method": "another_method"}, {"evaluation_run_id": "evaluation-two"},
                        {"connection_id": "not-a-connection"}, {"environment_version": self.other_environment}):
            with self.subTest(changes=changes), self.assertRaises(IdentityConflict) as caught:
                self.service(**changes)
            self.issue(caught.exception)
        self.assertEqual(lookup_request(self.store, original["journal_id"]), original)

    def test_scope_role_and_owner_checks_leave_no_partial_intent(self):
        cases = (
            {"scope_id": "procedure-two"}, {"actor_run_id": None},
            {"evaluation_run_id": "evaluation-two"},
            {"scope_id": "candidate-one", "actor_run_id": "candidate-one"},
            {"scope_id": "managed-one", "actor_run_id": "managed-one"},
            {"params": []}, {"request_id": ""}, {"method": ""},
            {"channel": "unknown"}, {"at": float("inf")}, {"params": {"bad": float("nan")}},
        )
        before = self.counts()
        for values in cases:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.service(**values)
        self.assertEqual(self.counts(), before)

    def test_program_scopes_and_candidate_channel_accept_json_arguments(self):
        first = self.service()
        second = self.service(scope_id="procedure-two", actor_run_id="procedure-two")
        self.assertNotEqual(first["journal_id"], second["journal_id"])
        generator = self.service(scope_id="generator-one", actor_run_id="generator-one")
        self.assertEqual(generator["evaluation_run_id"], "evaluation-one")
        for actor in ("candidate-one", "background-one"):
            request = self.service(channel="candidate_service", scope_id=actor, actor_run_id=actor, params=[1, None])
            self.assertEqual(request["params"], [1, None])
        for actor in ("procedure-one", "managed-one"):
            with self.assertRaises(ValueError):
                self.service(channel="candidate_service", scope_id=actor, actor_run_id=actor)

    def test_adapter_id_global_across_environments_and_service_ids_independent(self):
        first = self.adapter()
        self.service(request_id=first["request_id"])
        with self.assertRaises(IdentityConflict) as caught:
            self.adapter(environment_version=self.other_environment)
        self.issue(caught.exception)
        for values in ({"scope_id": "local"}, {"environment_version": None},
                       {"environment_version": self.interface},
                       {"environment_version": self.other_environment, "evaluation_run_id": "evaluation-one"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.adapter("new-id", **values)
        self.assertEqual(lookup_request(self.store, first["journal_id"]), first)

    def test_connection_and_parent_bindings_and_stable_internal_step(self):
        connection = self.connection()
        parent = self.service(connection_id=connection)
        child = self.adapter(parent_journal_id=parent["journal_id"], step_key="poll", method="poll", params={})
        self.assertEqual(child["evaluation_run_id"], parent["evaluation_run_id"])
        self.assertEqual(child["connection_id"], connection)
        self.assertEqual(child, self.adapter(parent_journal_id=parent["journal_id"], step_key="poll",
                                            method="poll", params={}))
        with self.assertRaises(IdentityConflict) as caught:
            self.adapter("new-id", parent_journal_id=parent["journal_id"], step_key="poll", method="poll", params={})
        self.issue(caught.exception)
        with self.assertRaises(IdentityConflict) as caught:
            self.adapter("new-id", parent_journal_id=parent["journal_id"], step_key="poll",
                         environment_version=self.other_environment)
        self.issue(caught.exception)
        for values in ({"parent_journal_id": parent["journal_id"]}, {"step_key": "orphan"},
                       {"parent_journal_id": parent["journal_id"], "step_key": "other",
                        "evaluation_run_id": "evaluation-two"},
                       {"connection_id": connection, "actor_run_id": "procedure-two"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.adapter("bad-new-id", **values)

    def test_unconfirmed_advances_and_method_terminal_freezes_business_snapshot(self):
        original = self.adapter(method="submit_call", params={"submission": "one"})
        journal = original["journal_id"]
        first = reconcile_request(self.store, journal, result_error(), at=5)
        self.assertIsNone(first["terminal"])
        pending = result_error(value={"status": "running"})
        self.assertEqual(reconcile_request(self.store, journal, pending)["unconfirmed"], pending)
        terminal = {"outcome": "ok", "value": {"status": "running", "call_id": "call-one"}}
        completed = reconcile_request(self.store, journal, terminal, at=6)
        self.assertEqual(completed["terminal_at"], 6)
        self.assertEqual(reconcile_request(self.store, journal, terminal, at=100), completed)
        self.assertEqual(reconcile_request(self.store, journal, result_error(), at=101), completed)
        with self.assertRaises(IdentityConflict) as caught:
            reconcile_request(self.store, journal, {"outcome": "ok", "value": {"status": "completed"}})
        self.issue(caught.exception)
        query = self.adapter("fresh-inspect", method="inspect_call", params={"call_id": "call-one"})
        current = {"outcome": "ok", "value": {"status": "completed"}}
        self.assertEqual(reconcile_request(self.store, query["journal_id"], current)["terminal"], current)
        self.assertEqual(lookup_request(self.store, journal), completed)

    def test_all_terminal_outcomes_and_unknown_error_codes_are_retained(self):
        for outcome in ("unsupported", "rejected", "failed"):
            request = self.service(request_id=outcome)
            terminal = result_error(outcome, code="future_vendor.error", value=None)
            finished = reconcile_request(self.store, request["journal_id"], terminal)
            self.assertEqual(finished["terminal"], terminal)
            self.assertIsNotNone(finished["terminal_at"])
        request = self.service(request_id="business-failed")
        terminal = {"outcome": "ok", "value": {"status": "failed"}}
        self.assertEqual(reconcile_request(self.store, request["journal_id"], terminal)["terminal"], terminal)

    def test_first_terminal_time_cannot_precede_acceptance_but_retries_keep_original(self):
        request = self.service(at=10)
        terminal = {"outcome": "ok", "value": None}
        with self.assertRaisesRegex(ValueError, "precede"):
            reconcile_request(self.store, request["journal_id"], terminal, at=9)
        self.assertEqual(lookup_request(self.store, request["journal_id"]), request)
        finished = reconcile_request(self.store, request["journal_id"], terminal, at=11)
        self.assertEqual(reconcile_request(self.store, request["journal_id"], terminal, at=1), finished)
        self.assertEqual(reconcile_request(self.store, request["journal_id"], result_error(), at=1), finished)

    def test_method_result_closed_shape_and_no_partial_updates(self):
        request = self.service()
        bad = [None, [], {}, {"outcome": "pending"}, {"outcome": "ok"},
               {"outcome": "ok", "value": None, "error": None}, {"outcome": "failed"},
               {"outcome": "ok", "value": None, "id": "wire-id"},
               {"outcome": "failed", "error": {"code": "error", "message": ""}},
               result_error(code=""), result_error(value=float("nan"))]
        error = result_error()
        error["error"]["message"] = 7
        bad.append(error)
        for result in bad:
            with self.subTest(result=result), self.assertRaises(ValueError):
                reconcile_request(self.store, request["journal_id"], result)
        self.assertEqual(lookup_request(self.store, request["journal_id"]), request)
        self.assertEqual(validate_method_result({"outcome": "ok", "value": None}), {"outcome": "ok", "value": None})

    def test_concurrent_different_terminal_results_preserve_winner_and_evidence(self):
        journal = self.service()["journal_id"]

        def finish(value):
            try:
                return reconcile_request(self.store, journal, {"outcome": "ok", "value": value})
            except IdentityConflict as error:
                return error

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(finish, range(4)))
        successes = [result for result in results if isinstance(result, dict)]
        conflicts = [result for result in results if isinstance(result, IdentityConflict)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 3)
        self.assertEqual(lookup_request(self.store, journal), successes[0])
        for conflict in conflicts:
            self.issue(conflict)

    def test_progress_recovery_after_actor_end_and_terminal_with_reserved_receipt(self):
        original = self.service()
        journal = original["journal_id"]
        progress = {"steps": {"open": {"id": "stable-open-id"}}}
        saved = save_request_progress(self.store, journal, progress)
        progress["steps"].clear()
        self.assertEqual(saved["progress"]["steps"]["open"]["id"], "stable-open-id")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET activity_ended_at=4 WHERE run_id='procedure-one'")
        self.assertEqual(self.service(), saved)
        self.service("new-query", method="inspect")  # Method/lifecycle policy belongs to the SDK.
        terminal = reconcile_request(self.store, journal, {"outcome": "ok", "value": None})
        for key in ("record_ingestion", "callback_sources", "score_admission", "execution_preparations", "control_change",
                    "call_submission", "call_reconciliation", "adapter_transport", "candidate_close", "procedure_service", "system_request_assignment", "call_record_observations"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "reserved"):
                save_request_progress(self.store, journal, {key: {}})
        receipt = {"record_ids": ["record-one"], "cursor": "cursor-one"}
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode({**saved["progress"], "record_ingestion": receipt}), journal))
        after = save_request_progress(self.store, journal, {"cleanup": "finished"})
        self.assertEqual(after["progress"], {"cleanup": "finished", "record_ingestion": receipt})
        self.assertEqual(after["terminal"], terminal["terminal"])
        self.assertEqual(after, save_request_progress(self.store, journal, after["progress"]))
        with self.assertRaises(IdentityConflict) as caught:
            save_request_progress(self.store, journal, {"record_ingestion": {"cursor": "new"}})
        self.issue(caught.exception)
        self.assertEqual(lookup_request(self.store, journal), after)

    def test_request_and_blob_rollback_if_persistence_fails(self):
        before = self.counts()

        def interrupted(db, value):
            put_json(db, value)
            raise RuntimeError("interrupted before request insert")

        with patch("optpilot._evaluation_requests.put_json", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.service(params={"never": "previously stored"})
        self.assertEqual(self.counts(), before)
        self.assertIsNotNone(self.service(params={"never": "previously stored"})["journal_id"])

    def test_conflict_evidence_failure_rolls_back_and_preserves_original(self):
        original = self.service()
        before = self.counts()
        from optpilot._evaluation_store import record_issue

        def interrupted(*args, **kwargs):
            record_issue(*args, **kwargs)
            raise RuntimeError("issue persistence interrupted")

        with patch("optpilot._evaluation_requests.record_issue", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.service(params={"different": True})
        self.assertEqual(self.counts(), before)
        self.assertEqual(lookup_request(self.store, original["journal_id"]), original)

    def test_param_blob_and_identity_digest_tampering_is_detected(self):
        original = self.service()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b'{"forged":true}', original["params_blob"]))
        with self.assertRaises(ValueError):
            lookup_request(self.store, original["journal_id"])
        other = self.service("other-id", params={"unrelated": True})
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_requests SET method='forged' WHERE journal_id=?", (other["journal_id"],))
        with self.assertRaisesRegex(ValueError, "integrity"):
            lookup_request(self.store, other["journal_id"])


if __name__ == "__main__":
    unittest.main()
