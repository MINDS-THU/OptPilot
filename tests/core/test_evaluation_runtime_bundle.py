"""Runtime archives preserve evidence text within the original run's ownership."""

import hashlib
import json
import subprocess
import sys
import unittest
from unittest.mock import patch
import warnings
import zipfile

import test_evaluation_activity_queries as activity_fixture

from optpilot import evaluation_report_bundle, evaluation_runtime_bundle as bundle
from optpilot._content_identity import canonical_json_bytes, request_digest
from optpilot._evaluation_store import put_json
from optpilot import _evaluation_runtime_archive_source as archive_source
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


class RuntimeBundleTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = activity_fixture.EvaluationActivityQueriesTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store = fixture.store
        self.version = fixture.version
        self.path = fixture.root / "runtime.zip"
        self.saved_call = ('{"call_id":"call-a","status":"succeeded","uncertainty":false,'
                           '"uncertain_about":[],"result_status":"available","result":1.00000000000000000001}')
        self.saved_result = ('{"status":"available","issues":[],"usage":[],'
                             '"value":{"wide":9007199254740993,"precise":1.00000000000000000001}}')
        program = fixture.document["spec"]["procedure"]
        interface = self.definition("interface", "EnvironmentInterface", {
            "operations": {"act": {"arguments_schema": True, "result_schema": True, "call_mode": "proactive"}},
            "events": {"tick": {"schema": True}},
        })
        self.environment = self.definition("created", "Environment", {
            "environment_interface": interface, "implementation": program, "mode": "create",
            "config": None, "backends": {},
        })
        fixture.edit("UPDATE evaluation_connections SET environment_version=?", (self.environment,))
        fixture.edit("UPDATE evaluation_runs SET activity_ended_at=10,sealed_at=11 WHERE id='a'")
        fixture.call("call-a")
        fixture.call("call-b", run="b")
        fixture.call("call-owner-conflict", actor_run="b")
        fixture.execution("execution-a")
        fixture.execution("execution-b", owners=("b",))
        fixture.execution("execution-shared", owners=("a", "b"))
        fixture.execution("execution-inherited", links=[{"kind": "execution", "id": "execution-a"}])
        fixture.edit("UPDATE evaluation_executions SET result_json=?", (self.saved_result,))
        self.call_envelope = self.record("call-record", "a", 1, {
            "type": "call_result", "call_id": "call-a", "result": {"wide": 9007199254740993, "text": "合成证据"},
        })
        self.measurement_envelope = self.record("owned-event", "a", 2, {"type": "event", "event": "tick", "data": 2})
        self.record("unlinked-same-system", "a", 3, {"type": "event", "event": "tick", "data": "global-marker"})
        self.record("foreign-call", "b", 1, {"type": "call_result", "call_id": "call-b", "result": "foreign-marker"})
        fixture.edit("UPDATE evaluation_calls SET state_json=?,record_ids_json=? WHERE call_id='call-a'",
                     (self.saved_call, encode(["call-record"])))
        fixture.edit("UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id='measurement-a'",
                     (encode(["owned-event"]),))
        fixture.edit("UPDATE evaluation_runs SET runtime_json=? WHERE id='a'",
                     (encode({"opaque": "runtime-envelope-marker"}),))

    def definition(self, artifact, kind, spec):
        return register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec},
                                   artifact_id=artifact)["ref"]

    def record(self, identity, run, sequence, body):
        sender, system = f"sender-{run}", f"system-{run}"
        envelope = {
            "system_id": system, "sender_id": sender, "message_id": "message-" + identity,
            "sequence": sequence, "system_time": None, "payload": body,
        }
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT OR IGNORE INTO evaluation_message_streams
                (sender_id,environment_version,system_id,registration_connection_id,registered_at)
                VALUES (?,?,?,?,2)""", (sender, self.environment, system, "connection-" + run))
            db.execute("""INSERT INTO evaluation_message_records
                (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type,call_id)
                VALUES (?,?,?,5,?,?,?,?,?,?)""",
                (identity, system, sequence, envelope["message_id"], sender, sequence, put_json(db, envelope),
                 body["type"], body.get("call_id")))
        return encode(envelope)

    def export(self):
        return bundle.export(self.store, self.version, "a", self.path, include_private=True)

    def test_original_runtime_evidence_is_available_offline(self):
        file = self.store / "experiments.sqlite3"
        before = hashlib.sha256(file.read_bytes()).hexdigest()
        exported = self.export()
        self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), before)
        self.store.rename(self.fixture.root / "moved-store")
        with patch("subprocess.Popen", side_effect=AssertionError("archive inspection must not execute programs")):
            archive = bundle.read(self.path)
        self.assertEqual(exported["counts"], {"calls": 1, "executions": 2, "system_records": 2})
        self.assertEqual(archive["metadata"]["omitted_counts"], {
            "shared_executions": 1, "shared_or_connected_measurement_links": 0,
        })
        self.assertEqual(bundle.inspect(self.path), archive["metadata"])
        self.assertEqual(archive["metadata"]["evaluation_version"], self.version)
        self.assertEqual(archive["metadata"]["evaluation_run_id"], "a")
        self.assertEqual(archive["evidence"]["calls"][0]["snapshot_json"], self.saved_call)
        self.assertEqual([row["id"] for row in archive["evidence"]["executions"]],
                         ["execution-a", "execution-inherited"])
        self.assertTrue(all(row["result_json"] == self.saved_result for row in archive["evidence"]["executions"]))
        records = archive["evidence"]["system_records"]
        self.assertEqual([row["envelope_json"] for row in records], [self.call_envelope, self.measurement_envelope])
        self.assertEqual(records[0]["call_id"], "call-a")
        self.assertEqual(records[1]["measurement_ids"], ["measurement-a"])
        for excluded in ("foreign-marker", "global-marker", "secret input", "secret credential", "same-native",
                         "runtime-envelope-marker", "execution-shared", "call-owner-conflict"):
            self.assertNotIn(excluded.encode("utf-8"), archive["evidence_json"])

    def test_shared_system_exports_only_positively_attributed_call_record(self):
        self.fixture.edit("UPDATE evaluation_connections SET system_id='system-a' WHERE connection_id='connection-b'")
        self.export()
        data = bundle.read(self.path)
        self.assertEqual([row["id"] for row in data["evidence"]["system_records"]], ["call-record"])
        self.assertEqual(data["metadata"]["omitted_counts"]["shared_or_connected_measurement_links"], 1)

    def test_measurement_condition_computation_does_not_replace_system_source_evidence(self):
        computation = "computation-initial-check"
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_computations
                (computation_id,evaluation_run_id,purpose,owner_version,function_pointer,cause_key,
                 input_blob,resolution_json,output_blob,finished_at)
                VALUES (?,'a','initial_check',?,'/spec/background/checks/0/compute','initial-check',?,'{}',?,4)""",
                (computation, self.version, put_json(db, {"source": "owned-event"}), put_json(db, True)))
            db.execute("UPDATE evaluation_measurements SET condition_records_json=? WHERE measurement_id='measurement-a'",
                       (encode([computation]),))
        self.export()
        evidence = bundle.read(self.path)["evidence"]
        self.assertEqual([row["id"] for row in evidence["system_records"]], ["call-record", "owned-event"])

    def test_measurement_reference_with_missing_system_record_still_fails(self):
        self.fixture.edit("UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id='measurement-a'",
                          (encode(["missing-system-record"]),))
        with self.assertRaisesRegex(ValueError, "original Environment and system"):
            self.export()
        self.assertFalse(self.path.exists())

    def test_external_system_exports_only_positively_attributed_call_record(self):
        program = self.fixture.document["spec"]["procedure"]
        connected = self.definition("connected", "Environment", {
            "environment_interface": self.definition("connected-interface", "EnvironmentInterface",
                                                     {"operations": {}, "events": {}}),
            "implementation": program, "mode": "connect", "config": None, "backends": {},
        })
        self.fixture.edit("UPDATE evaluation_connections SET environment_version=? WHERE connection_id='connection-a'",
                          (connected,))
        self.fixture.edit("UPDATE evaluation_message_streams SET environment_version=? WHERE sender_id='sender-a'",
                          (connected,))
        self.export()
        data = bundle.read(self.path)
        self.assertEqual([row["id"] for row in data["evidence"]["system_records"]], ["call-record"])
        self.assertEqual(data["metadata"]["omitted_counts"]["shared_or_connected_measurement_links"], 1)

    def test_preview_private_flag_and_owner_fences(self):
        with patch.object(bundle, "_raw_json", side_effect=AssertionError("preview must not read raw evidence")):
            preview = bundle.preview(self.store, self.version, "a")
        self.assertEqual(preview["owned_calls"], 1)
        self.assertTrue(preview["requires_private_opt_in"])
        self.assertNotIn("合成证据", json.dumps(preview, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, "include-private"):
            bundle.export(self.store, self.version, "a", self.path)
        with self.assertRaisesRegex(ValueError, "sealed"):
            bundle.export(self.store, self.version, "b", self.path, include_private=True)
        with self.assertRaises(ValueError):
            bundle.export(self.store, self.environment, "a", self.path, include_private=True)
        self.assertFalse(self.path.exists())

    def test_rejects_source_record_with_wrong_call_or_environment(self):
        self.fixture.edit("UPDATE evaluation_calls SET record_ids_json=? WHERE call_id='call-a'",
                          (encode(["owned-event"]),))
        with self.assertRaisesRegex(ValueError, "owning call"):
            self.export()
        self.fixture.edit("UPDATE evaluation_calls SET record_ids_json=? WHERE call_id='call-a'",
                          (encode(["call-record"]),))
        self.fixture.edit("UPDATE evaluation_message_streams SET environment_version=? WHERE sender_id='sender-a'",
                          (self.version,))
        with self.assertRaisesRegex(ValueError, "Environment and system"):
            self.export()
        self.assertFalse(self.path.exists())

    def test_rehashed_envelope_modification_fails_frozen_identity(self):
        self.export()
        with zipfile.ZipFile(self.path) as archived:
            manifest = json.loads(archived.read("manifest.json"))
            evidence = json.loads(archived.read("evidence.json"))
        record = evidence["system_records"][0]
        record["envelope_json"] = record["envelope_json"].replace("合成证据", "改写证据")
        payload = canonical_json_bytes(evidence)
        manifest["evidence"] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
        manifest["archive_digest"] = request_digest([
            bundle.FORMAT, manifest["run"], manifest["observed_at"], manifest["evidence"],
        ])
        with zipfile.ZipFile(self.path, "w") as tampered:
            tampered.writestr("manifest.json", canonical_json_bytes(manifest))
            tampered.writestr("evidence.json", payload)
        with self.assertRaisesRegex(ValueError, "frozen blob identity"):
            bundle.inspect(self.path)

    def test_oversized_source_and_duplicate_zip_members_fail(self):
        with patch.object(archive_source, "MAX_ITEM_BYTES", 1), self.assertRaisesRegex(ValueError, "evidence size"):
            self.export()
        self.assertFalse(self.path.exists())
        self.export()
        original = self.path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.path.read_bytes(), original)
        with warnings.catch_warnings(), zipfile.ZipFile(self.path, "a") as archive:
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("evidence.json", b"{}")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            bundle.inspect(self.path)

    def test_cli_and_archive_format_separation(self):
        def command(*args):
            return subprocess.run([sys.executable, "-m", "optpilot", "evaluation", "runtime-bundle", *map(str, args)],
                                  cwd=self.fixture.root, check=True, capture_output=True).stdout

        opts = ("--store", self.store, "--evaluation-version", self.version, "--run-id", "a")
        self.assertTrue(json.loads(command("preview", *opts))["requires_private_opt_in"])
        command("export", self.path, *opts, "--include-private")
        self.store.rename(self.fixture.root / "moved-store")
        self.assertEqual(json.loads(command("inspect", self.path))["format"], bundle.FORMAT)
        self.assertEqual(command("show", self.path), bundle.read(self.path)["evidence_json"])
        with self.assertRaises(ValueError):
            evaluation_report_bundle.inspect(self.path)
