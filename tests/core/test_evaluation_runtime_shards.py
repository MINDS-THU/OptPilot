"""Sharded runtime archives keep exact evidence and verify the complete inventory."""

import hashlib
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_evaluation_runtime_bundle as fixture_module

from optpilot import evaluation_runtime_bundle as legacy, evaluation_runtime_shards as shards
from optpilot import _evaluation_runtime_archive_source as archive_source
from optpilot._content_identity import canonical_json_bytes
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction


class RuntimeShardTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = fixture_module.RuntimeBundleTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.path = fixture.fixture.root / "sharded"
        self.store, self.version = fixture.store, fixture.version

    def export(self):
        return shards.export(self.store, self.version, "a", self.path, include_private=True)

    def hashes(self):
        ledger = self.store / "experiments.sqlite3"
        wal = ledger.with_suffix(".sqlite3-wal")
        return (
            hashlib.sha256(ledger.read_bytes()).hexdigest(),
            hashlib.sha256(wal.read_bytes() if wal.exists() else b"").hexdigest(),
        )

    def test_large_run_preserves_private_values_and_ownership_offline(self):
        with database(self.store) as db, transaction(db):
            db.executemany("""INSERT INTO evaluation_executions(
                execution_id,backend_id,submission_id,backend_execution_id,backend_binding_json,
                backend_description_json,input_blob,prepared_json,request_blob,request_digest,
                versions_json,state_json,result_json,links_json,cause_journal_id,created_at,updated_at)
                SELECT ?,backend_id,?,backend_execution_id,backend_binding_json,backend_description_json,
                input_blob,prepared_json,request_blob,request_digest,versions_json,state_json,result_json,
                links_json,cause_journal_id,created_at,updated_at
                FROM evaluation_executions WHERE execution_id='execution-a'""",
                           ((f"execution-{i:04d}", f"submission-{i:04d}") for i in range(4096)))
        before = self.hashes()
        with self.assertRaisesRegex(ValueError, "graph limit"):
            self.fixture.export()
        metadata = self.export()
        self.assertEqual(self.hashes(), before)
        self.assertEqual(metadata["counts"], {"calls": 1, "executions": 4098, "system_records": 2})
        self.assertEqual(metadata["omitted_counts"]["shared_executions"], 1)
        self.assertEqual([part["count"] for part in metadata["shards"]], [3, 4096, 2])
        self.store.rename(self.store.with_name("offline-source"))
        self.assertEqual(shards.inspect(self.path)["archive_digest"], metadata["archive_digest"])
        context = json.loads(shards.read_shard(self.path, 1))
        self.assertEqual(context["calls"][0]["snapshot_json"], self.fixture.saved_call)
        self.assertEqual([item["envelope_json"] for item in context["system_records"]],
                         [self.fixture.call_envelope, self.fixture.measurement_envelope])
        executions = [item for number in (2, 3) for item in json.loads(shards.read_shard(self.path, number))]
        self.assertEqual([item["id"] for item in executions[:2]], ["execution-a", "execution-inherited"])
        self.assertEqual(
            {item["id"] for item in executions},
            {"execution-a", "execution-inherited", *(f"execution-{i:04d}" for i in range(4096))},
        )
        self.assertTrue(all(item["result_json"] == self.fixture.saved_result for item in executions))

    def test_rehashed_duplicate_in_later_shard_rejects_entire_archive(self):
        with patch.object(shards, "_TARGET_BYTES", 1):
            self.export()
        manifest_path = self.path / "manifest.json"
        last_path = self.path / "shard-0003.json"
        duplicate = (self.path / "shard-0002.json").read_bytes()
        last_path.write_bytes(duplicate)
        with self.assertRaisesRegex(ValueError, "checksum|file size"):
            shards.read_shard(self.path, 1)
        manifest = json.loads(manifest_path.read_bytes())
        manifest["shards"][-1].update(size=len(duplicate), sha256=hashlib.sha256(duplicate).hexdigest())
        manifest["archive_digest"] = shards._digest(manifest)
        manifest_path.write_bytes(canonical_json_bytes(manifest))
        with self.assertRaisesRegex(ValueError, "Duplicate execution ID"):
            shards.read_shard(self.path, 1)

    def test_failed_source_does_not_publish_an_incomplete_archive(self):
        self.fixture.fixture.edit(
            "UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id='measurement-a'",
            (encode([f"record-{i}" for i in range(4097)]),),
        )
        with patch.object(archive_source, "MAX_MEASUREMENT_REFERENCES", 4096), self.assertRaisesRegex(
            ValueError, "oversized runtime system record references",
        ):
            self.export()
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.glob(".optpilot-evaluation-shards-*")), [])

    def test_calls_messages_and_measurement_references_spill_without_losing_values(self):
        added = 4096
        records = ["owned-event", *(f"record-{i}" for i in range(added))]
        with database(self.store) as db, transaction(db):
            db.executemany("""INSERT INTO evaluation_calls(
                call_id,actor_run_id,submission_id,submission_blob,submission_digest,measurement_id,
                assignment_id,assignment_revision,operation,principal_json,request_id,state_json,created_at,updated_at)
                SELECT ?,actor_run_id,?,submission_blob,submission_digest,measurement_id,
                assignment_id,assignment_revision,operation,principal_json,request_id,?,created_at,updated_at
                FROM evaluation_calls WHERE call_id='call-a'""",
                           ((f"call-{i}", f"call-submission-{i}",
                             self.fixture.saved_call.replace('"call-a"', f'"call-{i}"')) for i in range(added)))
            for i, identity in enumerate(records[1:], 4):
                envelope = {
                    "system_id": "system-a", "sender_id": "sender-a", "message_id": f"message-{i}",
                    "sequence": i, "system_time": None, "payload": {"type": "event", "event": "tick", "data": i},
                }
                db.execute("""INSERT INTO evaluation_message_records
                    (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type)
                    VALUES (?,'system-a',?,5,?,'sender-a',?,?,'event')""",
                           (identity, i, envelope["message_id"], i, put_json(db, envelope)))
            db.execute("UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id='measurement-a'",
                       (encode(records),))
        before = self.hashes()
        exported = self.export()
        self.assertEqual(self.hashes(), before)
        self.assertEqual(exported["format"], shards.PAGED_FORMAT)
        self.assertEqual(exported["counts"], {"calls": added + 1, "executions": 2, "system_records": added + 2})
        self.assertEqual([part["kind"] for part in exported["shards"]],
                         ["context", "calls", "calls", "system_records", "system_records", "executions"])
        self.store.rename(self.store.with_name("offline-source"))
        self.assertEqual(shards.inspect(self.path)["archive_digest"], exported["archive_digest"])
        result = [json.loads(shards.read_shard(self.path, part["number"])) for part in exported["shards"]]
        self.assertEqual(result[0]["omitted"], exported["omitted_counts"])
        self.assertEqual(result[1][0]["snapshot_json"], self.fixture.saved_call)
        self.assertEqual(result[2][-1]["snapshot_json"], self.fixture.saved_call.replace('"call-a"', '"call-4095"'))
        self.assertEqual(result[3][0]["envelope_json"], self.fixture.call_envelope)
        self.assertEqual({row["id"] for row in result[3][1:] + result[4]}, set(records))
        self.assertTrue(all(row["measurement_ids"] == ["measurement-a"] for row in result[3][1:] + result[4]))

    def test_rehashed_missing_call_attribution_fails_across_context_shards(self):
        with patch.object(shards, "_CONTEXT_TARGET_BYTES", 1):
            self.export()
        manifest_file = self.path / "manifest.json"
        manifest = json.loads(manifest_file.read_bytes())
        self.assertEqual(manifest["format"], shards.PAGED_FORMAT)
        for number, update in (
            (2, {"record_ids": ["absent-owned-record"]}),
            (3, {"call_id": None, "measurement_ids": ["measurement-a"]}),
        ):
            part = self.path / shards._part_name(number)
            items = json.loads(part.read_bytes())
            items[0].update(update)
            payload = canonical_json_bytes(items)
            part.write_bytes(payload)
            manifest["shards"][number - 1].update(size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        manifest["archive_digest"] = shards._digest(manifest)
        manifest_file.write_bytes(canonical_json_bytes(manifest))
        with self.assertRaisesRegex(ValueError, "missing owned call records"):
            shards.read_shard(self.path, 1)

    def test_mismatched_indexed_owner_fails_before_publication(self):
        self.fixture.fixture.edit(
            "UPDATE evaluation_activity_execution_scope SET evaluation_run_id='a' WHERE execution_id='execution-b'",
        )
        with self.assertRaisesRegex(ValueError, "ownership index differs"):
            self.export()
        self.assertFalse(self.path.exists())

    def test_cli_requires_private_opt_in_and_keeps_legacy_zip_compatible(self):
        def cli(*args, check=True):
            return subprocess.run(
                [sys.executable, "-m", "optpilot", "evaluation", "runtime-bundle", *map(str, args)],
                cwd=self.path.parent, capture_output=True, check=check,
            )

        source = ("--store", self.store, "--evaluation-version", self.version, "--run-id", "a")
        self.assertEqual(json.loads(cli("preview", *source, "--sharded").stdout)["format"], shards.FORMAT)
        denied = cli("export", self.path, *source, "--sharded", check=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b"--include-private", denied.stderr)
        cli("export", self.path, *source, "--sharded", "--include-private")
        self.assertEqual(json.loads(cli("inspect", self.path).stdout)["format"], shards.FORMAT)
        self.assertEqual(cli("show", self.path, "--shard", 1).stdout, (self.path / "shard-0001.json").read_bytes())
        no_shard = cli("show", self.path, check=False)
        self.assertNotEqual(no_shard.returncode, 0)
        self.assertEqual(no_shard.stdout, b"")

        zip_path = self.path.with_suffix(".zip")
        cli("export", zip_path, *source, "--include-private")
        self.assertEqual(json.loads(cli("inspect", zip_path).stdout)["format"], legacy.FORMAT)
        self.assertEqual(cli("show", zip_path).stdout, legacy.read(zip_path)["evidence_json"])
