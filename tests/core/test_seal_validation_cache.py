"""Candidate cache tests against real ledger fixtures; no native work."""
from copy import deepcopy
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_evaluation_executions as fixture
from optpilot import _evaluation_executions as executions
from optpilot import _evaluation_lifecycle as lifecycle
from optpilot._experiment_store import database, encode


class SealValidationCacheTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.EvaluationExecutionsTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.first = self.f.ready()
        self.second = self.f.ready(submission_id="second", input={"input": 8})

    def test_schema_success_is_keyed_by_content_and_failures_are_retried(self):
        executions._check_schema_bytes.cache_clear()
        self.addCleanup(executions._check_schema_bytes.cache_clear)
        value = {"properties": {"name": {"type": "string"}}}
        with patch.object(executions, "_embedded_schema_errors", wraps=executions._embedded_schema_errors) as check:
            executions._schema(value, "input_schema")
            executions._schema(deepcopy(value), "input_schema")
            self.assertEqual(check.call_count, 1)
            value["properties"]["name"]["type"] = "invalid"
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "input_schema: invalid JSON Schema"):
                    executions._schema(value, "input_schema")
            self.assertEqual(check.call_count, 3)
            with patch.object(executions, "_MAX_CACHED_SCHEMA_BYTES", 1):
                executions._schema({"type": "integer"}, "result_schema")
                executions._schema({"type": "integer"}, "result_schema")
            self.assertEqual(check.call_count, 5)
        self.assertEqual(executions._check_schema_bytes.cache_info().currsize, 1)

    def test_default_reader_is_uncached_and_explicit_snapshot_reuses_successes(self):
        with database(self.f.store) as db:
            db.execute("BEGIN")
            with patch.object(executions, "_description", wraps=executions._description) as description, \
                 patch.object(executions, "_binding", wraps=executions._binding) as binding:
                original = [executions._read_execution(db, row["execution_id"]) for row in (self.first, self.second)]
                self.assertEqual((description.call_count, binding.call_count), (2, 2))
                description.reset_mock(); binding.reset_mock()
                cache = executions._ExecutionValidationCache(db)
                cached = [executions._read_execution(db, row["execution_id"], validation_cache=cache)
                          for row in (self.first, self.second)]
                self.assertEqual(cached, original)
                self.assertEqual((description.call_count, binding.call_count), (1, 1))
                cache.close()

    def test_keys_include_complete_description_and_binding(self):
        with database(self.f.store) as db:
            db.execute("BEGIN")
            cache = executions._ExecutionValidationCache(db)
            with patch.object(executions, "_description", wraps=executions._description) as description, \
                 patch.object(executions, "_binding", wraps=executions._binding) as binding:
                cache.validate(db, self.f.binding, self.f.description)
                changed_description = {**self.f.description, "input_schema": True}
                cache.validate(db, self.f.binding, changed_description)
                changed_binding = {**self.f.binding, "credentials": {"token": "vault/other"}}
                cache.validate(db, changed_binding, changed_description)
                self.assertEqual((description.call_count, binding.call_count), (2, 3))
            cache.close()

    def test_failed_schema_and_binding_checks_are_never_cached(self):
        with database(self.f.store) as db:
            db.execute("BEGIN")
            cache = executions._ExecutionValidationCache(db)
            invalid_description = {**self.f.description, "input_schema": {"type": "not-a-type"}}
            with patch.object(executions, "_description", wraps=executions._description) as description:
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        cache.validate(db, self.f.binding, invalid_description)
                self.assertEqual(description.call_count, 2)
            invalid_binding = {**self.f.binding, "config": None}
            with patch.object(executions, "_binding", wraps=executions._binding) as binding:
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        cache.validate(db, invalid_binding, self.f.description)
                self.assertEqual(binding.call_count, 2)
            cache.close()

    def test_writes_invalidate_manifest_and_file_successes_in_same_transaction(self):
        for target in ("manifest", "file"):
            with self.subTest(target=target), database(self.f.store) as db:
                db.execute("BEGIN")
                cache = executions._ExecutionValidationCache(db)
                cache.validate(db, self.f.binding, self.f.description)
                manifest_id = self.f.directory["ref"]
                manifest = json.loads(bytes(db.execute("SELECT bytes FROM blobs WHERE id=?", (manifest_id,)).fetchone()[0]))
                blob_id = manifest_id if target == "manifest" else next(x["blob"] for x in manifest["entries"] if x["kind"] == "file")
                db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corrupt", blob_id))
                messages = []
                for use_cache in (False, True, True):
                    with self.assertRaises(ValueError) as caught:
                        executions._read_execution(db, self.first["execution_id"],
                            validation_cache=cache if use_cache else None)
                    messages.append(str(caught.exception))
                self.assertEqual(messages[0], messages[1])
                self.assertEqual(messages[1], messages[2])
                cache.close()
                db.rollback()

    def test_two_audits_never_reuse_cache_across_commit_and_rebegin(self):
        created = []
        original = executions._ExecutionValidationCache
        def capture(db):
            cache = original(db); created.append(cache); return cache
        with database(self.f.store) as db, patch.object(lifecycle, "_ExecutionValidationCache", side_effect=capture):
            db.execute("BEGIN")
            lifecycle._blockers(db, "run-a", settled=True)
            self.assertTrue(created[0]._closed)
            self.assertEqual(len(created[0]._successful), 0)
            before = db.total_changes
            path = db.execute("PRAGMA database_list").fetchone()[2]
            db.commit()
            with sqlite3.connect(path) as other:
                other.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corrupt", self.f.directory["ref"]))
            db.execute("BEGIN")
            self.assertEqual(db.total_changes, before)
            with self.assertRaises(ValueError):
                lifecycle._blockers(db, "run-a", settled=True)
            self.assertEqual(len(created), 2)
            self.assertTrue(all(c._closed for c in created))
            self.assertTrue(all(not c._successful for c in created))
            # A leaked, already closed object cannot supply an earlier success.
            with self.assertRaises(ValueError):
                executions._read_execution(db, self.first["execution_id"], validation_cache=created[0])

    def test_autocommit_and_wrong_connection_do_not_reuse_successes(self):
        with database(self.f.store) as db, database(self.f.store) as other:
            cache = executions._ExecutionValidationCache(db)
            with patch.object(executions, "_binding", wraps=executions._binding) as binding:
                cache.validate(db, self.f.binding, self.f.description)
                cache.validate(db, self.f.binding, self.f.description)
                self.assertEqual(binding.call_count, 2)
                db.execute("BEGIN"); other.execute("BEGIN")
                cache.validate(db, self.f.binding, self.f.description)
                cache.validate(other, self.f.binding, self.f.description)
                cache.validate(other, self.f.binding, self.f.description)
                self.assertEqual(binding.call_count, 5)
            cache.close()

    def test_every_execution_still_checks_its_own_payload_and_owner(self):
        corruptions = {
            "input_blob": "sha256:" + "0" * 64,
            "request_digest": "sha256:" + "0" * 64,
            "backend_id": "wrong-backend",
            "backend_execution_id": "unconfirmed-native-id",
            "cause_journal_id": self.f.cause("run-b"),
            "prepared_json": encode({**self.f.prepared, "ready": False}),
            "versions_json": encode(["wrong/version"]),
            "state_json": encode({"status": "not-a-state", "uncertainty": False, "native": None}),
            "result_json": encode({"status": "not-a-result", "usage": [], "issues": []}),
            "links_json": encode([{"kind": "evaluation_run", "id": "does-not-exist"}]),
        }
        for column, value in corruptions.items():
            with self.subTest(column=column), database(self.f.store) as db:
                db.execute("BEGIN")
                if column == "input_blob":
                    db.execute("INSERT INTO blobs(id, bytes) VALUES (?, ?)", (value, b"invalid-json"))
                db.execute(f"UPDATE evaluation_executions SET {column}=? WHERE execution_id=?",
                           (value, self.second["execution_id"]))
                cache = executions._ExecutionValidationCache(db)
                with patch.object(executions, "_binding", wraps=executions._binding) as binding:
                    executions._read_execution(db, self.first["execution_id"], validation_cache=cache)
                    messages = []
                    for use_cache in (True, False):
                        with self.assertRaises(ValueError) as caught:
                            executions._read_execution(db, self.second["execution_id"],
                                validation_cache=cache if use_cache else None)
                        messages.append(str(caught.exception))
                    self.assertEqual(messages[0], messages[1])
                    self.assertEqual(binding.call_count, 1 if column in ("input_blob", "request_digest") else 2)
                cache.close(); db.rollback()

    def test_bound_256_evicts_old_success_and_revalidates_it(self):
        with database(self.f.store) as db:
            db.execute("BEGIN")
            cache = executions._ExecutionValidationCache(db)
            for i in range(129):
                cache.validate(db, self.f.binding, {**self.f.description, "backend_id": f"backend-{i}"})
                self.assertLessEqual(len(cache._successful), 256)
            with patch.object(executions, "_description", wraps=executions._description) as description, \
                 patch.object(executions, "_binding", wraps=executions._binding) as binding:
                cache.validate(db, self.f.binding, {**self.f.description, "backend_id": "backend-0"})
                self.assertEqual((description.call_count, binding.call_count), (1, 1))
            cache.close()


if __name__ == "__main__":
    unittest.main()
