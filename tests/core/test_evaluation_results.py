"""Fixed scoring boundaries, irreversible supersession and report snapshots."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._content_identity import canonical_json_bytes, request_digest
from optpilot._docker_execution_contract import MAX_JSON, MAX_SCORE_STDIN_BYTES
from optpilot._evaluation_computations import admit_computation, finish_computation, read_computation
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import accept_request, lookup_request, save_request_progress
from optpilot._evaluation_results import (
    ScoreRejected, _report, admit_score, finish_report, finish_score, read_report, read_score, trigger_report,
)
from optpilot._evaluation_sources import score_source_resolver
from optpilot._evaluation_store import IdentityConflict, put_json
from optpilot._experiment_store import database, encode, read_database, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import admit_candidate, admit_evaluation, allocate_evaluation
from optpilot.evaluation_queries import evaluation_report
from optpilot.sdk.protocol import DEFAULT_MAX_LINE_BYTES, decode_json, encode_json


def boundary(position, wall_time=8, system_time=None):
    return {"position": position, "wall_time": wall_time, "system_time": system_time}


class EvaluationResultsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "entry.txt").write_text("Frozen declarations; no function is executed.\n")
        function = {"source": freeze_directory(self.store, source), "command": ["never-run"]}
        self.function = function
        program = {**function, "options_schema": True}
        interface = self.save("interface", "EnvironmentInterface", {
            "operations": {"set": {"arguments_schema": {"type": "number"}, "result_schema": True, "call_mode": "proactive"}},
            "events": {"tick": {"schema": True}}})
        self.environment = self.save("environment", "Environment", {
            "environment_interface": interface, "implementation": program, "mode": "connect", "config": None, "backends": {},
        })
        self.task = self.save("task", "Task", {
            "environment_interface": interface, "parameters": True, "decisions": {"x": {
                "operations": ["set"], "arguments_scope": function, "value_schema": {"type": "number"},
                "call_mode": "proactive", "observe": {"sources": {}, "project": function, "schema": True}}},
            "context": {"sources": {}, "project": function, "schema": True},
            "score": {"sources": {"p": {"kind": "parameters"}, "history": {
                "kind": "events", "name": "tick", "take": "history", "window": "measurement", "missing": "pass"}},
                "compute": function, "schema": {"type": "number"}, "interpretation": {"objectives": {}, "constraints": []}},
        })
        instance = {"task": self.task, "parameters": None, "background": {"prepare": [], "checks": [], "programs": {}}}
        self.instance = self.save("instance", "TaskInstance", instance)
        self.other_instance = self.save("other-instance", "TaskInstance", instance)
        self.candidate = self.save("candidate", "Candidate", {"implementations": [{"task": self.task, "bindings": {
            "value": {"kind": "value", "decision": "x", "value": 1, "invoke": {"when": "on_start", "operation": "set"}}}}]})
        self.evaluation_spec = {
            "instances": [self.instance, self.other_instance], "participants": {"p": self.candidate, "q": self.candidate},
            "assignments": [{"participant": "p", "instances": [self.instance]},
                            {"participant": "q", "instances": [self.instance]},
                            {"participant": "p", "instances": [self.instance]}],
            "environments": {"main": self.environment}, "procedure": program, "procedure_options": None,
            "permissions": function, "trials": {}, "budget": {"limits": []}, "report": {},
        }
        self.run = self.launch("run", self.evaluation_spec)
        self.connection("connection-one", "system-one", 10)
        self.connection("connection-two", "system-two", 50)
        self.measurement("m1")
        self.measurement("m2", connection="connection-two")

    def save(self, name, kind, spec):
        if kind == "Task" and hasattr(self, "score_override"):
            spec = copy.deepcopy(spec)
            spec["score"].update(self.score_override)
        return register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}, artifact_id=name)["ref"]

    def launch(self, name, spec):
        version = self.save(name, "Evaluation", spec)
        runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": {"backends": {}, "participants": {}}}
        allocate_evaluation(self.store, version, runtime, run_id=name, at=1)
        return admit_evaluation(self.store, name, resolution={}, at=2)

    def connection(self, identity, system, position):
        request = accept_request(self.store, channel="adapter", scope_id="", request_id="open-" + identity,
                                 method="open", params={}, environment_version=self.environment,
                                 evaluation_run_id=self.run["id"], at=3)
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_systems(system_id,coordinator_id,clock_mode,last_position,boundary_json,first_seen_at)
                VALUES (?,'coordinator','external',?,?,3)""", (system, position, encode(boundary(position))))
            db.execute("""INSERT INTO evaluation_connections
                (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,initial_blob,
                 events_json,adapter_description_json,resolution_json,session_json,opened_at)
                VALUES (?,?,?,?,?,?,'[]','{}','{}','{}',3)""",
                (identity, self.run["id"], self.environment, system, request["journal_id"], put_json(db, None)))

    def measurement(self, identity, *, status="completed", connection="connection-one", participant="p",
                    purpose="final", instance=None, start=True, end=True):
        candidate_run = admit_candidate(self.store, self.run["id"], participant, self.candidate, self.task,
                                       candidate_run_id="candidate-" + self.run["id"] + participant, at=3)
        with database(self.store) as db, transaction(db):
            submission = {"id": identity}
            db.execute("""INSERT INTO evaluation_measurements
                (measurement_id,submission_id,submission_blob,submission_digest,evaluation_run_id,participant,purpose,
                 task_instance_version,candidate_version,candidate_run_id,connection_id,status,start_json,end_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,3,8)""",
                (identity, "submission-" + identity, put_json(db, submission), request_digest(submission), self.run["id"],
                 participant, purpose, instance or self.instance, self.candidate, candidate_run["id"], connection, status,
                 encode(boundary(2, 4)) if start else None, encode(boundary(5, 7)) if end else None))

    def request(self, identity, ids):
        return accept_request(self.store, channel="service", scope_id=self.run["procedure_run_id"],
                              actor_run_id=self.run["procedure_run_id"], request_id=identity, method="score",
                              params={"measurement_ids": ids}, at=9)

    def sources(self, db, measurement, context):
        return {"sources": {"p": {"available": True, "value": None}, "history": {"available": True, "value": []}},
                "evidence": {"record_ids": [], "gaps": [], "errors": {}}}

    def admit(self, ids, identity=None, resolver=None):
        request = self.request(identity or "score-" + "-".join(ids), ids)
        return admit_score(self.store, request["journal_id"], resolve_sources=resolver or self.sources, at=10)

    def finish(self, score, value=1, *, failed=False):
        computation = admit_computation(self.store, self.run["id"], purpose="score", owner_version=self.task,
                                        function_pointer="/spec/score/compute", cause_key=score["score_id"],
                                        cause_journal_id=score["service_journal_id"], input=score["input"], resolution={})
        if failed:
            finish_computation(self.store, computation["computation_id"], error={"message": "compute failed"}, at=11)
            result = {"score_id": score["score_id"], "measurement_ids": score["measurement_ids"],
                      "status": "failed", "error": "compute failed"}
        else:
            finish_computation(self.store, computation["computation_id"], output=value, at=11)
            result = {"score_id": score["score_id"], "measurement_ids": score["measurement_ids"], "status": "complete", "value": value}
        return finish_score(self.store, score["score_id"], result, computation_id=computation["computation_id"], at=12)

    def row(self, report, participant="p"):
        return next(row for row in report["rows"] if row["participant"] == participant)

    def test_ordered_distinct_samples_freeze_each_system_boundary_once(self):
        resolver = Mock(side_effect=self.sources)
        score = self.admit(["m2", "m1"], resolver=resolver)
        self.assertEqual([sample["context"]["measurement_id"] for sample in score["input"]["samples"]], ["m2", "m1"])
        self.assertEqual([sample["context"]["read_at"]["position"] for sample in score["input"]["samples"]], [50, 10])
        self.assertTrue(all(sample["context"]["read_at"]["system_time"] is None for sample in score["input"]["samples"]))
        self.assertTrue(all(sample["context"]["read_at"]["wall_time"] == 10 for sample in score["input"]["samples"]))
        self.assertEqual(resolver.call_count, 2)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET last_position=11,boundary_json=? WHERE system_id='system-one'", (encode(boundary(11, 9)),))
        retry = admit_score(self.store, score["service_journal_id"], resolve_sources=Mock(side_effect=AssertionError("reread")), at=20)
        self.assertEqual(retry, score)
        later = self.admit(["m1"], identity="later")
        self.assertEqual(later["input"]["samples"][0]["context"]["read_at"]["position"], 11)

    @unittest.skipUnless(os.name == "posix", "POSIX-only backend authority")
    def test_large_score_retries_fixed_input_and_stages_the_original_utf8(self):
        sender, count = "score-sender", 4_326
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET last_position=?, boundary_json=? WHERE system_id='system-one'",
                       (count + 2, encode(boundary(count + 2))))
            db.execute("UPDATE evaluation_measurements SET end_json=? WHERE measurement_id='m1'",
                       (encode(boundary(count + 2, 7)),))
            db.execute("""INSERT INTO evaluation_message_streams
                (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                VALUES (?,?,'system-one','connection-one',3)""", (sender, self.environment))
            for sequence in range(1, count + 1):
                message_id = f"message-{sequence}"
                payload = {"type": "event", "event": "tick", "data": {"lot": f"批次-{sequence}", "detail": "a" * 310}}
                envelope = {"message_id": message_id, "sender_id": sender, "system_id": "system-one",
                            "sequence": sequence, "system_time": None, "payload": payload}
                db.execute("""INSERT INTO evaluation_message_records
                    (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                    VALUES (?,'system-one',?,6,?,?,?,?,'event')""",
                    (f"record-{sequence}", sequence + 2, message_id, sender, sequence, put_json(db, envelope)))
        score = self.admit(["m1"], resolver=score_source_resolver(senders_by_measurement={"m1": [sender]}))
        expected = encode_json(score["input"], max_bytes=MAX_SCORE_STDIN_BYTES)
        self.assertGreater(len(expected), DEFAULT_MAX_LINE_BYTES)
        backend = DockerExecutionBackend(self.root / "score-backend", resource_store=self.store,
                                         image_id="sha256:" + "a" * 64, enable_score_inputs=True)
        coordinator = object.__new__(BatchMeasurementCoordinator)
        coordinator.store, coordinator.run_id, coordinator.function_backend = self.store, self.run["id"], backend
        args = {"cause": f"score:{score['score_id']}:compute", "purpose": "score", "owner": self.task,
                "pointer": "/spec/score/compute", "journal_id": score["service_journal_id"]}

        def make_writable():
            for directory, _, _ in os.walk(backend.directory):
                os.chmod(directory, 0o755)

        self.addCleanup(make_writable)
        with patch.object(backend, "_connect", side_effect=[None, OSError("transient backend outage"), None, None]), \
                patch.object(backend, "_create", side_effect=OSError("test stops after staging")), \
                patch.object(backend, "prepare_score", wraps=backend.prepare_score) as prepare:
            first = coordinator.function(**args, input_factory=lambda: score["input"])
            self.assertEqual(first["attempts"], [])
            self.assertEqual(first["resolution"]["limits"]["max_input_bytes"], MAX_SCORE_STDIN_BYTES)
            self.assertEqual(first["resolution"]["prepared"]["request"]["stdin_profile"], "score")
            retried = coordinator.function(**args, input_factory=Mock(side_effect=AssertionError("reread")))
        self.assertEqual(retried["computation_id"], first["computation_id"])
        self.assertEqual(prepare.call_count, 3)
        self.assertEqual(len(retried["attempts"]), 1)
        execution = read_execution(self.store, retried["attempts"][0])
        self.assertEqual(execution["request"], first["resolution"]["prepared"]["request"])
        submission = execution["submission_id"]
        staged = backend.directory / "jobs" / backend._name(submission) / "runtime" / "request.json"
        request = decode_json(staged.read_bytes(), max_bytes=MAX_JSON)
        self.assertEqual(request["stdin"].encode(), expected + b"\n")

    def test_precondition_rejection_is_frozen_and_never_supersedes(self):
        prior = self.finish(self.admit(["m1"]))
        self.measurement("open", status="closing", end=False)
        self.measurement("no-interval", status="failed", start=False, end=False)
        self.measurement("other-instance", instance=self.other_instance)
        cases = [([], "invalid_arguments"), (["m1", "m1"], "invalid_arguments"),
                 (["open"], "measurement_not_closed"), (["no-interval"], "no_measurement_interval"),
                 (["m1", "other-instance"], "invalid_arguments")]
        for index, (ids, code) in enumerate(cases):
            request = self.request("bad-" + str(index), ids)
            with self.assertRaises(ScoreRejected) as caught:
                admit_score(self.store, request["journal_id"], resolve_sources=Mock(side_effect=AssertionError("must not read")), at=10)
            self.assertEqual(caught.exception.result["error"]["code"], code)
            self.assertEqual(lookup_request(self.store, request["journal_id"])["terminal"], caught.exception.result)
        self.assertIsNone(read_score(self.store, prior["score_id"])["superseded_by_score_id"])
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='completed',end_json=? WHERE measurement_id='open'", (encode(boundary(5)),))
        with self.assertRaises(ScoreRejected):
            admit_score(self.store, self.request("bad-2", ["open"])["journal_id"], resolve_sources=self.sources)
        self.assertIsNotNone(self.admit(["open"], identity="after-close")["score_id"])

    def test_missing_error_auto_incomplete_and_confirmed_gap_priority(self):
        def unavailable(db, measurement, context):
            value = self.sources(db, measurement, context)
            value["sources"]["p"] = {"available": False}
            value["evidence"]["errors"]["p"] = "unavailable"
            return value
        score = self.admit(["m1"], resolver=unavailable)
        self.assertEqual(score["result"]["status"], "incomplete")
        self.assertIsNone(score["computation_id"])
        self.assertEqual(lookup_request(self.store, score["service_journal_id"])["terminal"]["value"], score["result"])

        def gap(db, measurement, context):
            value = self.sources(db, measurement, context)
            value["sources"]["history"] = {"available": False}
            value["evidence"]["gaps"] = ["history"]
            return value
        gapped = self.finish(self.admit(["m1"], identity="gap-success", resolver=gap), 7)
        self.assertEqual(gapped["result"]["status"], "incomplete")
        self.assertEqual(gapped["result"]["value"], 7)
        failed = self.finish(self.admit(["m2"], identity="gap-failure", resolver=gap), failed=True)
        self.assertEqual(failed["result"]["status"], "failed")

    def test_empty_history_and_incomplete_business_value_are_available_evidence(self):
        from optpilot._evaluation_records import _record_view, register_message_stream

        register_message_stream(self.store, connection_id="connection-one", sender_id="business", coordinator_id="coordinator", at=3)
        envelope = {"message_id": "business-message", "sender_id": "business", "system_id": "system-one", "sequence": 1,
                    "system_time": None, "payload": {"type": "event", "event": "tick", "data": {"result_status": "incomplete"}}}
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_message_records
                (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                VALUES ('business-record','system-one',3,6,'business-message','business',1,?,'event')""", (put_json(db, envelope),))

        def history(db, measurement, context):
            value = self.sources(db, measurement, context)
            row = db.execute("SELECT * FROM evaluation_message_records WHERE record_id='business-record'").fetchone()
            value["sources"]["history"]["value"] = [_record_view(db, row)]
            value["evidence"]["record_ids"] = ["business-record"]
            return value
        self.assertEqual(self.finish(self.admit(["m1"], resolver=history))["result"]["status"], "complete")
        self.assertEqual(self.finish(self.admit(["m2"]))["result"]["status"], "complete")

    def test_finished_computation_and_matching_input_output_are_required(self):
        score = self.admit(["m1"])
        result = {"score_id": score["score_id"], "measurement_ids": ["m1"], "status": "complete", "value": 4}
        with self.assertRaises(ValueError):
            finish_score(self.store, score["score_id"], result)
        computation = admit_computation(self.store, self.run["id"], purpose="score", owner_version=self.task,
                                        function_pointer="/spec/score/compute", cause_key="correct-input",
                                        cause_journal_id=score["service_journal_id"], input=score["input"], resolution={})
        with self.assertRaisesRegex(ValueError, "frozen observed"):
            finish_score(self.store, score["score_id"], result, computation_id=computation["computation_id"])
        finish_computation(self.store, computation["computation_id"], output=3, at=11)
        with self.assertRaisesRegex(ValueError, "raw output"):
            finish_score(self.store, score["score_id"], result, computation_id=computation["computation_id"], at=12)
        self.assertIsNone(read_score(self.store, score["score_id"])["result"])
        self.assertIsNone(lookup_request(self.store, score["service_journal_id"])["terminal"])
        bad_input = admit_computation(self.store, self.run["id"], purpose="score", owner_version=self.task,
                                      function_pointer="/spec/score/compute", cause_key="different-input",
                                      cause_journal_id=score["service_journal_id"], input={"samples": []}, resolution={})
        finish_computation(self.store, bad_input["computation_id"], output=4, at=11)
        with self.assertRaisesRegex(ValueError, "exact frozen input"):
            finish_score(self.store, score["score_id"], result, computation_id=bad_input["computation_id"], at=12)

    def test_new_score_after_seal_rejected_but_old_admission_replays(self):
        score = self.admit(["m1"])
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_runs SET sealed_at=20 WHERE id=?", (self.run["id"],))
        self.assertEqual(admit_score(self.store, score["service_journal_id"], resolve_sources=Mock(side_effect=AssertionError("reread"))), score)
        with self.assertRaisesRegex(ValueError, "unsealed"):
            self.admit(["m2"])

    def test_admission_boundary_and_completion_time_order(self):
        request = self.request("too-early", ["m1"])
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET end_json=? WHERE measurement_id='m1'", (encode(boundary(5, 11)),))
        with self.assertRaisesRegex(ValueError, "sealed measurement end"):
            admit_score(self.store, request["journal_id"], resolve_sources=self.sources, at=10)
        self.assertIsNone(lookup_request(self.store, request["journal_id"])["terminal"])

    def test_admission_cannot_predate_known_record_availability_or_measurement_update(self):
        score = self.admit(["m1"], identity="already-admitted")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET boundary_json=? WHERE system_id='system-one'", (encode(boundary(10, 20)),))
        resolver = Mock(side_effect=AssertionError("must not read before known evidence exists"))
        with self.assertRaisesRegex(ValueError, "evidence prerequisites"):
            self.admit(["m1"], identity="before-records", resolver=resolver)
        self.assertEqual(admit_score(self.store, score["service_journal_id"], resolve_sources=resolver, at=10), score)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET boundary_json=? WHERE system_id='system-one'", (encode(boundary(10, 8)),))
            db.execute("UPDATE evaluation_measurements SET updated_at=20 WHERE measurement_id='m1'")
        with self.assertRaisesRegex(ValueError, "measurement or evidence prerequisites"):
            self.admit(["m1"], identity="before-measurement-update", resolver=resolver)

    def test_interpretation_missing_null_boolean_and_nonnumber_targets_fail_with_raw_output_retained(self):
        self.score_override = {"schema": True, "interpretation": {"objectives": {"/target": "maximize"}, "constraints": ["/residual"]}}
        self.setUp()
        values = [{"residual": 0}, {"target": None, "residual": 0}, {"target": True, "residual": 0},
                  {"target": "3", "residual": 0}, {"target": [], "residual": 0},
                  {"target": 3, "residual": None}, {"target": 3, "residual": False}, {"target": 3}]
        for index, value in enumerate(values):
            with self.subTest(value=value):
                finished = self.finish(self.admit(["m1"], identity="interpretation-" + str(index)), value=value)
                self.assertEqual(finished["result"]["status"], "failed")
                self.assertIn("Score.interpretation", finished["result"]["error"])
                self.assertNotIn("value", finished["result"])
                self.assertEqual(read_computation(self.store, finished["computation_id"])["output"], value)
                self.assertEqual(lookup_request(self.store, finished["service_journal_id"])["terminal"],
                                 {"outcome": "ok", "value": finished["result"]})

    def test_interpretation_escaped_array_and_empty_key_pointers_and_positive_residual(self):
        self.score_override = {"schema": True, "interpretation": {
            "objectives": {"/a~1b/~0value/0": "maximize", "/": "minimize"}, "constraints": ["/residual"]}}
        self.setUp()
        value = {"a/b": {"~value": [1.5]}, "": 0, "residual": 4}
        self.assertEqual(self.finish(self.admit(["m1"]), value=value)["result"]["status"], "complete")
        missing_index = {"a/b": {"~value": []}, "": 0, "residual": -1}
        self.assertEqual(self.finish(self.admit(["m2"]), value=missing_index)["result"]["status"], "failed")

    def test_interpretation_root_pointer_accepts_arbitrary_finite_integer_without_float_conversion(self):
        self.score_override = {"schema": True, "interpretation": {"objectives": {"": "minimize"}, "constraints": [""]}}
        self.setUp()
        huge = 10**1000
        finished = self.finish(self.admit(["m1"]), value=huge)
        self.assertEqual(finished["result"], {"score_id": finished["score_id"], "measurement_ids": ["m1"], "status": "complete", "value": huge})
        self.assertEqual(self.finish(self.admit(["m2"]), value=False)["result"]["status"], "failed")

    def test_interpretation_array_index_must_be_canonical_and_existing(self):
        self.score_override = {"schema": True, "interpretation": {"objectives": {"/values/01": "minimize"}, "constraints": []}}
        self.setUp()
        finished = self.finish(self.admit(["m1"]), value={"values": [1, 2]})
        self.assertEqual(finished["result"]["status"], "failed")
        object_key = self.finish(self.admit(["m2"]), value={"values": {"01": 2}})
        self.assertEqual(object_key["result"]["status"], "complete")

    def test_invalid_source_result_and_record_scope_are_rejected_atomically(self):
        for index, change in enumerate((
            lambda value: value["sources"]["p"].pop("value"),
            lambda value: value["sources"]["history"].update(available=False),
            lambda value: value["evidence"]["record_ids"].append("unknown-record"),
            lambda value: value["evidence"]["gaps"].append("p"),
        )):
            def invalid(db, measurement, context):
                value = self.sources(db, measurement, context)
                change(value)
                return value
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.admit(["m1"], identity="source-invalid-" + str(index), resolver=invalid)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_scores").fetchone()[0], 0)

    def test_shared_system_source_proof_checks_environment_but_allows_other_evaluation(self):
        other_environment = self.save("other-environment", "Environment",
                                      read_definition(self.store, self.environment)["document"]["spec"])
        for label, environment, position in (("foreign", other_environment, 3), ("shared", self.environment, 4)):
            spec = copy.deepcopy(self.evaluation_spec)
            spec["environments"] = {"main": environment}
            owner = self.launch(label + "-evaluation", spec)
            opened = accept_request(self.store, channel="adapter", scope_id="", request_id="open-" + label,
                                    method="open", params={}, environment_version=environment,
                                    evaluation_run_id=owner["id"], at=3)
            sender = "sender-" + label
            envelope = {"message_id": "message-" + label, "sender_id": sender, "system_id": "system-one",
                        "sequence": 1, "system_time": None, "payload": {"type": "event", "event": "tick", "data": None}}
            with database(self.store) as db, transaction(db):
                db.execute("""INSERT INTO evaluation_connections
                    (connection_id,evaluation_run_id,environment_version,system_id,open_journal_id,initial_blob,
                     events_json,adapter_description_json,resolution_json,session_json,opened_at)
                    VALUES (?,?,?,'system-one',?,?,'[]','{}','{}','{}',3)""",
                    ("connection-" + label, owner["id"], environment, opened["journal_id"], put_json(db, None)))
                db.execute("""INSERT INTO evaluation_message_streams
                    (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                    VALUES (?,?,'system-one',?,3)""", (sender, environment, "connection-" + label))
                db.execute("""INSERT INTO evaluation_message_records
                    (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                    VALUES (?,'system-one',?,6,?,?,1,?,'event')""",
                    ("record-" + label, position, "message-" + label, sender, put_json(db, envelope)))

        def resolve(record_id):
            def snapshot(db, measurement, context):
                from optpilot._evaluation_records import _record_view

                value = self.sources(db, measurement, context)
                value["evidence"]["record_ids"] = [record_id]
                original = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (record_id,)).fetchone()
                value["sources"]["history"]["value"] = [_record_view(db, original)]
                return value
            return snapshot

        with self.assertRaisesRegex(ValueError, "Environment/system/read_at"):
            self.admit(["m1"], identity="wrong-environment", resolver=resolve("record-foreign"))
        shared = self.admit(["m1"], identity="shared-environment", resolver=resolve("record-shared"))
        proof = lookup_request(self.store, shared["service_journal_id"])["progress"]["score_admission"]
        self.assertEqual(proof["samples"][0]["record_ids"], ["record-shared"])

    def test_supersession_is_whole_score_irreversible_and_at_admission(self):
        joint = self.finish(self.admit(["m1", "m2"]))
        replacement = self.admit(["m2"], identity="replacement")
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.row(report)["status"], "running")
        self.assertEqual(self.row(report)["scores"], [])
        self.finish(replacement)
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.row(report)["status"], "incomplete")
        self.assertEqual(self.row(report)["measurement_ids"], ["m1", "m2"])
        self.assertEqual(read_score(self.store, joint["score_id"])["superseded_by_score_id"], replacement["score_id"])
        refill = self.finish(self.admit(["m1"], identity="refill"))
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.row(report)["status"], "complete")
        self.assertEqual([value["score_id"] for value in self.row(report)["scores"]], [replacement["score_id"], refill["score_id"]])
        failed = self.finish(self.admit(["m2"], identity="failed"), failed=True)
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.row(report)["status"], "failed")
        self.assertIn(failed["result"], self.row(report)["scores"])

    def test_late_old_completion_stays_history_and_retry_does_not_supersede(self):
        old = self.admit(["m1"])
        new = self.finish(self.admit(["m1"], identity="new"))
        self.finish(old, 9)
        admit_score(self.store, old["service_journal_id"], resolve_sources=Mock(side_effect=AssertionError("reread")))
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual([score["score_id"] for score in self.row(report)["scores"]], [new["score_id"]])

    def test_nonfinal_and_cross_participant_scores_do_not_replace_report_scores(self):
        original = self.finish(self.admit(["m1"]))
        self.measurement("aux", purpose="auxiliary")
        self.measurement("q-measurement", participant="q")
        for ids in (["m1", "aux"], ["m1", "q-measurement"]):
            score = self.finish(self.admit(ids))
            self.assertIsNone(score["report_participant"])
        self.assertIsNone(read_score(self.store, original["score_id"])["superseded_by_score_id"])

    def test_score_result_schema_failure_and_terminal_freeze(self):
        score = self.finish(self.admit(["m1"]), value={"invalid": True})
        self.assertEqual(score["result"]["status"], "failed")
        self.assertNotIn("value", score["result"])
        self.assertEqual(lookup_request(self.store, score["service_journal_id"])["terminal"]["outcome"], "ok")
        with self.assertRaises(IdentityConflict):
            finish_score(self.store, score["score_id"], {**score["result"], "error": "changed"})
        self.assertEqual(read_score(self.store, score["score_id"]), score)

    def test_source_contract_failure_rolls_back_score_and_supersession(self):
        original = self.finish(self.admit(["m1"]))
        request = self.request("bad-source", ["m1"])
        def broken(db, measurement, context):
            put_json(db, {"would": "leak"})
            return {"sources": {}, "evidence": {"record_ids": [], "gaps": [], "errors": {}}}
        with database(self.store) as db:
            before = db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "aliases"):
            admit_score(self.store, request["journal_id"], resolve_sources=broken, at=10)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], before)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_scores").fetchone()[0], 1)
        self.assertIsNone(read_score(self.store, original["score_id"])["superseded_by_score_id"])
        self.assertIsNone(lookup_request(self.store, request["journal_id"])["terminal"])

    def test_score_and_report_change_share_transaction_and_failure_rolls_back_both(self):
        score = self.admit(["m1"])
        pending = read_report(self.store, self.run["id"])
        self.assertEqual(self.row(pending)["status"], "running")
        self.finish(score)
        completed = read_report(self.store, self.run["id"])
        self.assertGreater(completed["revision"], pending["revision"])
        self.assertEqual(self.row(completed)["scores"][0]["score_id"], score["score_id"])
        request = self.request("interrupted-admission", ["m1"])
        with patch("optpilot._evaluation_results._refresh_report_if_supported", side_effect=RuntimeError("report persistence interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                admit_score(self.store, request["journal_id"], resolve_sources=self.sources, at=15)
        self.assertIsNone(read_score(self.store, score["score_id"])["superseded_by_score_id"])
        self.assertEqual(read_report(self.store, self.run["id"]), completed)
        self.assertNotIn("score_admission", lookup_request(self.store, request["journal_id"])["progress"])

    def test_wrong_score_parameter_shape_has_durable_rejected_reply(self):
        request = accept_request(self.store, channel="service", scope_id=self.run["procedure_run_id"],
                                 actor_run_id=self.run["procedure_run_id"], request_id="extra-score-param", method="score",
                                 params={"measurement_ids": ["m1"], "extra": True}, at=9)
        with self.assertRaises(ScoreRejected):
            admit_score(self.store, request["journal_id"], resolve_sources=self.sources, at=10)
        self.assertEqual(lookup_request(self.store, request["journal_id"])["terminal"]["error"]["code"], "invalid_arguments")

    def test_input_identity_tampering_is_rejected(self):
        score = self.admit(["m1"])
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_scores SET frozen_input_blob=? WHERE score_id=?",
                       (put_json(db, {"samples": []}), score["score_id"]))
        with self.assertRaisesRegex(ValueError, "protected admission"):
            read_score(self.store, score["score_id"])

    def test_parallel_same_service_admits_only_once_and_progress_cannot_change_snapshot(self):
        request = self.request("parallel", ["m1"])
        resolver = Mock(side_effect=self.sources)
        with ThreadPoolExecutor(max_workers=4) as pool:
            scores = list(pool.map(lambda _: admit_score(self.store, request["journal_id"], resolve_sources=resolver, at=10), range(4)))
        self.assertTrue(all(score == scores[0] for score in scores))
        self.assertEqual(resolver.call_count, 1)
        with self.assertRaises(IdentityConflict):
            save_request_progress(self.store, request["journal_id"], {"score_admission": {"forged": True}})
        saved = save_request_progress(self.store, request["journal_id"], {"work": "pending"})
        self.assertEqual(saved["progress"]["score_admission"]["input_blob"], scores[0]["frozen_input_blob"])

    def test_report_assignment_dedup_procedure_terminal_and_measurement_reason_precedence(self):
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(len(report["rows"]), 2)
        self.assertEqual(self.row(report, "q")["status"], "running")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET state_json=? WHERE run_id=?",
                       (encode({"status": "failed", "uncertainty": False}), self.run["procedure_run_id"]))
            db.execute("UPDATE evaluation_measurements SET status='cancelled' WHERE measurement_id='m1'")
        self.finish(self.admit(["m1", "m2"]))
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.row(report, "q")["status"], "failed")
        self.assertEqual(self.row(report)["status"], "cancelled")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET status='failed' WHERE measurement_id='m2'")
        self.assertEqual(self.row(trigger_report(self.store, self.run["id"]))["status"], "failed")

    def test_no_measurement_row_uses_only_confirmed_procedure_state(self):
        for state, expected in (({"status": "failed", "uncertainty": True}, "running"),
                                ({"status": "cancelled", "uncertainty": False}, "cancelled"),
                                ({"status": "rejected", "uncertainty": False}, "failed"),
                                ({"status": "succeeded", "uncertainty": False}, "missing")):
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_actors SET state_json=? WHERE run_id=?", (encode(state), self.run["procedure_run_id"]))
            self.assertEqual(self.row(trigger_report(self.store, self.run["id"]), "q")["status"], expected)

    def aggregate_fixture(self, *, schema=None):
        spec = copy.deepcopy(self.evaluation_spec)
        spec["report"] = {"aggregate": self.function, "schema": {"type": "number"} if schema is None else schema}
        self.run = self.launch("aggregate-run", spec)

    def complete_report(self, report, value=1, *, error=None):
        computation = admit_computation(self.store, self.run["id"], purpose="aggregate", owner_version=self.run["evaluation"],
                                        function_pointer="/spec/report/aggregate", cause_key="report-" + str(report["revision"]),
                                        input=report["rows"], resolution={})
        result = {"rows": report["rows"]}
        if error is None:
            finish_computation(self.store, computation["computation_id"], output=value)
            result["aggregate"] = value
        else:
            finish_computation(self.store, computation["computation_id"], error={"message": error})
            result["error"] = error
        return finish_report(self.store, self.run["id"], report["revision"], result, computation_id=computation["computation_id"])

    def test_report_pending_and_out_of_order_completion_keep_latest_saved_result(self):
        self.aggregate_fixture()
        first = trigger_report(self.store, self.run["id"])
        self.assertIsNone(read_report(self.store, self.run["id"]))
        self.assertEqual(read_report(self.store, self.run["id"], revision=1), first)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET state_json=? WHERE run_id=?",
                       (encode({"status": "succeeded", "uncertainty": False}), self.run["procedure_run_id"]))
        second = trigger_report(self.store, self.run["id"])
        self.assertEqual(second["revision"], 2)
        current = self.complete_report(second, value=2)
        self.complete_report(first, value=1)
        self.assertEqual(read_report(self.store, self.run["id"]), current)
        self.assertEqual(trigger_report(self.store, self.run["id"]), current)

    def test_aggregate_failure_and_invalid_output_are_frozen_and_unchanged_reads_do_not_compute(self):
        self.aggregate_fixture()
        pending = trigger_report(self.store, self.run["id"])
        report = self.complete_report(pending, value={"invalid": True})
        self.assertIn("error", report["result"])
        self.assertNotIn("aggregate", report["result"])
        with patch("optpilot._evaluation_results.put_json", side_effect=AssertionError("must not rewrite")):
            self.assertEqual(trigger_report(self.store, self.run["id"]), report)
            self.assertEqual(read_report(self.store, self.run["id"]), report)
        with self.assertRaises(IdentityConflict):
            finish_report(self.store, self.run["id"], report["revision"], {"rows": report["rows"], "error": "changed"})

    def test_empty_assignments_still_save_report_and_no_aggregate_means_no_mean(self):
        spec = copy.deepcopy(self.evaluation_spec)
        spec["assignments"] = []
        self.run = self.launch("empty", spec)
        report = trigger_report(self.store, self.run["id"])
        self.assertEqual(report["result"], {"rows": []})
        self.assertEqual(read_report(self.store, self.run["id"]), report)

    def report_detail(self, revision):
        return evaluation_report(self.store, self.run["evaluation"], self.run["id"], revision=revision)

    def report_procedure_state(self, status):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_actors SET state_json=? WHERE run_id=?",
                       (encode({"status": status, "uncertainty": False}), self.run["procedure_run_id"]))

    def test_report_detail_keeps_exact_frozen_revisions_and_distinct_aggregate_values(self):
        no_aggregate = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.report_detail(no_aggregate["revision"]), {"status": "available", "report": {
            "revision": no_aggregate["revision"], "triggered_at": no_aggregate["triggered_at"],
            "finished_at": no_aggregate["finished_at"], "rows": no_aggregate["rows"],
            "aggregate": {"status": "not_configured"},
        }})
        self.aggregate_fixture(schema=True)
        first = trigger_report(self.store, self.run["id"])
        self.assertEqual(self.report_detail(first["revision"])["report"], {
            "revision": first["revision"], "triggered_at": first["triggered_at"], "finished_at": None,
            "rows": first["rows"], "aggregate": {"status": "pending"},
        })
        self.report_procedure_state("succeeded")
        second = self.complete_report(trigger_report(self.store, self.run["id"]), value=False)
        first_done = self.complete_report(first, value=None)
        self.report_procedure_state("failed")
        third = self.complete_report(trigger_report(self.store, self.run["id"]), error="评测汇总失败")

        self.assertEqual([first_done["revision"], second["revision"], third["revision"]], [1, 2, 3])
        self.assertEqual([self.report_detail(revision)["report"]["rows"][0]["status"] for revision in (1, 2, 3)],
                         ["running", "missing", "failed"])
        for snapshot, aggregate in ((first_done, {"status": "value", "value": None}),
                                    (second, {"status": "value", "value": False}),
                                    (third, {"status": "error", "message": "评测汇总失败"})):
            detail = self.report_detail(snapshot["revision"])["report"]
            self.assertEqual(detail, {
                **{key: snapshot[key] for key in ("revision", "triggered_at", "finished_at", "rows")},
                "aggregate": aggregate,
            })
        self.assertIs(self.report_detail(2)["report"]["aggregate"]["value"], False)

    def test_report_detail_requires_exact_valid_version_owner_and_positive_revision(self):
        other = self.launch("other-run", self.evaluation_spec)
        for ref, owner, message in (
            ("v-" + "f" * 64, self.run["id"], "Unknown definition version"),
            (self.candidate, self.run["id"], "Expected Evaluation"),
            (self.run["evaluation"], "unknown", "Unknown Evaluation run"),
            (self.run["evaluation"], other["id"], "Unknown Evaluation run"),
        ):
            with self.subTest(ref=ref, owner=owner), self.assertRaisesRegex(ValueError, message):
                evaluation_report(self.store, ref, owner, revision=1)
        for revision in (True, 0, -1, None, "1", 1.0, 900, 2**63):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.report_detail(revision)
        with database(self.store) as db, transaction(db):
            raw = db.execute("SELECT spec FROM versions WHERE id=?", (self.run["evaluation"],)).fetchone()[0]
            db.execute("UPDATE versions SET spec=? WHERE id=?", (raw + " ", self.run["evaluation"]))
        with self.assertRaisesRegex(ValueError, "content integrity"):
            self.report_detail(1)

    def test_report_detail_caps_combined_bytes_and_never_loads_oversized_payload(self):
        self.aggregate_fixture(schema=True)
        snapshot = trigger_report(self.store, self.run["id"])
        rows = snapshot["rows"]
        limit = 256 * 1024
        overhead = len(canonical_json_bytes(rows)) + len(canonical_json_bytes({"rows": rows, "aggregate": ""}))
        count, remainder = divmod(limit - overhead, len("界".encode()))
        value = "界" * count + "x" * remainder
        revision = self.complete_report(snapshot, value=value)["revision"]
        self.assertEqual(self.report_detail(revision)["report"]["aggregate"], {"status": "value", "value": value})

        @contextmanager
        def guard(store):
            with read_database(store) as db:
                def bounded_row(cursor, row):
                    self.assertFalse(any(isinstance(item, (str, bytes)) and len(item) > 65536 for item in row))
                    return sqlite3.Row(cursor, row)
                db.row_factory = bounded_row
                yield db

        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_reports SET result_json=? WHERE evaluation_run_id=? AND revision=?",
                       (encode({"rows": rows, "aggregate": value + "x"}), self.run["id"], revision))
        with patch("optpilot.evaluation_queries.read_database", guard), \
                patch("optpilot.evaluation_queries._report") as load_report:
            self.assertEqual(self.report_detail(revision), {"status": "too_large"})
            load_report.assert_not_called()
            # An oversized rows blob alone must also trigger the budget.
            with database(self.store) as db, transaction(db):
                large_rows = [{**rows[0], "participant": "x" * limit}]
                db.execute("""UPDATE evaluation_reports SET rows_blob=?,rows_digest=?,result_json=NULL,finished_at=NULL
                              WHERE evaluation_run_id=? AND revision=?""",
                           (put_json(db, large_rows), request_digest(large_rows), self.run["id"], revision))
            self.assertEqual(self.report_detail(revision), {"status": "too_large"})
            load_report.assert_not_called()

    def test_report_detail_size_and_projection_share_read_only_snapshot(self):
        self.aggregate_fixture(schema=True)
        snapshot = trigger_report(self.store, self.run["id"])
        revision = snapshot["revision"]
        connections = []

        @contextmanager
        def guard(store):
            with read_database(store) as db:
                connections.append(db)
                def authorize(action, table, column, _schema, _trigger):
                    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                        return sqlite3.SQLITE_DENY
                    if (action == sqlite3.SQLITE_READ and table == "evaluation_runs"
                            and column in {"runtime_json", "resolution_json"}):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                db.set_authorizer(authorize)
                yield db

        def finish_between_queries(db, owner, number):
            self.assertIs(db, connections[0])
            self.complete_report(snapshot, value=False)
            return _report(db, owner, number)

        with patch("optpilot.evaluation_queries.read_database", guard), \
                patch("optpilot.evaluation_queries.database", side_effect=AssertionError("read only")), \
                patch("optpilot.evaluation_queries._report", side_effect=finish_between_queries):
            self.assertEqual(self.report_detail(revision)["report"]["aggregate"], {"status": "pending"})
        self.assertEqual(len(connections), 1)
        self.assertEqual(self.report_detail(revision)["report"]["aggregate"], {"status": "value", "value": False})

    def test_report_detail_rechecks_digest_and_saved_result_rows(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_reports SET result_json='null' WHERE evaluation_run_id=? AND revision=1",
                       (self.run["id"],))
        with self.assertRaisesRegex(ValueError, "does not match its frozen rows"):
            self.report_detail(1)
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_reports SET rows_digest='wrong' WHERE evaluation_run_id=? AND revision=1",
                       (self.run["id"],))
        with self.assertRaisesRegex(ValueError, "rows digest"):
            self.report_detail(1)


if __name__ == "__main__":
    unittest.main()
