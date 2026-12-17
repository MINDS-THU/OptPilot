"""Portable Evaluation reports preserve one fixed revision and its read-only scope."""

from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
import warnings
import zipfile

import test_evaluation_results as results_fixture

from optpilot import evaluation_report_bundle as bundle
from optpilot._content_identity import BlobRef, canonical_json_bytes, request_digest
from optpilot._evaluation_computations import admit_computation, finish_computation
from optpilot._evaluation_results import finish_report, trigger_report
from optpilot._experiment_store import database, encode, read_database, transaction


class EvaluationReportBundleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = results_fixture.EvaluationResultsTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.unrelated_run = fixture.run
        fixture.aggregate_fixture(schema=True)
        self.store = fixture.store
        self.version, self.run_id = fixture.run["evaluation"], fixture.run["id"]
        self.archive = fixture.root / "report.zip"

        self.large_value = {"measurements": [9007199254740993, 10**80], "note": "合成报告内容"}
        first = trigger_report(self.store, self.run_id, at=3)
        self.finish(first, at=4, value=self.large_value)
        fixture.connection("bundle-connection", "bundle-system", 9007199254740996)
        fixture.measurement("bundle-measurement", connection="bundle-connection")
        self.edit("""UPDATE evaluation_measurements SET start_json=?,end_json=?,issues_json=?
                     WHERE measurement_id='bundle-measurement'""", (
            encode(results_fixture.boundary(9007199254740993, 4)),
            encode(results_fixture.boundary(9007199254740996, 7)),
            encode([{"detail": "private-observation-marker"}]),
        ))
        fixture.report_procedure_state("succeeded")
        self.finish(trigger_report(self.store, self.run_id, at=11), at=12, value=None)
        fixture.report_procedure_state("failed")
        self.finish(trigger_report(self.store, self.run_id, at=20), at=21, error="合成错误")
        self.edit("UPDATE evaluation_runs SET resolution_json=? WHERE id=?",
                  (encode({"detail": "private-resolution-marker"}), self.run_id))
        # Seed the saved lifecycle fence: report writers above use real APIs,
        # while the program/connection cleanup that precedes sealing is separate.
        self.edit("UPDATE evaluation_runs SET activity_ended_at=30,sealed_at=40 WHERE id=?", (self.run_id,))

    def edit(self, query, args=()):
        with database(self.store) as db, transaction(db):
            db.execute(query, args)

    def finish(self, report, *, at, value=None, error=None):
        revision = report["revision"]
        computation = admit_computation(
            self.store, self.run_id, purpose="aggregate", owner_version=self.version,
            function_pointer="/spec/report/aggregate", cause_key=f"archive-report-{revision}",
            input=report["rows"], resolution={},
        )
        computation_id = computation["computation_id"]
        if error is None:
            finish_computation(self.store, computation_id, output=value, at=at + 1)
            result = {"rows": report["rows"], "aggregate": value}
        else:
            finish_computation(self.store, computation_id, error={"message": error}, at=at + 1)
            result = {"rows": report["rows"], "error": error}
        finish_report(self.store, self.run_id, revision, result, computation_id=computation_id, at=at + 2)

    def stored_report(self, revision):
        with read_database(self.store) as db:
            saved = db.execute("""SELECT blobs.bytes, reports.result_json, reports.rows_blob, reports.rows_digest
                                  FROM evaluation_reports reports JOIN blobs ON blobs.id=reports.rows_blob
                                  WHERE reports.evaluation_run_id=? AND reports.revision=?""",
                               (self.run_id, revision)).fetchone()
        return saved[0], saved[1].encode("utf-8"), saved[2], saved[3]

    def export(self, revision=1, *, path=None):
        path = self.archive if path is None else path
        bundle.export(self.store, self.version, self.run_id, path, revision=revision, include_private=True)
        return path

    def rewrite(self, *, transform, rehash=False):
        with zipfile.ZipFile(self.archive) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(members.pop("manifest.json"))
        transform(members, manifest)
        if rehash:
            manifest["members"] = {name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                                   for name, data in members.items()}
        target = self.fixture.root / "rewritten.zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("manifest.json", canonical_json_bytes(manifest))
            for name, data in members.items():
                archive.writestr(name, data)
        return target

    def test_exact_completed_revisions_can_be_read_offline(self):
        saved = [self.stored_report(revision) for revision in (1, 2, 3)]
        with patch.object(bundle, "time") as clock:
            clock.time.return_value = 60
            paths = [self.export(revision, path=self.fixture.root / f"report-{revision}.zip")
                     for revision in (1, 2, 3)]
        self.store.rename(self.fixture.root / "moved-store")

        with patch("subprocess.Popen", side_effect=AssertionError("archive must not run source")), \
                patch.object(zipfile.ZipFile, "extract", side_effect=AssertionError("archive must not extract")), \
                patch.object(zipfile.ZipFile, "extractall", side_effect=AssertionError("archive must not extract")):
            for revision, path, expected, aggregate_status in zip((1, 2, 3), paths, saved, ("value", "value", "error")):
                with self.subTest(revision=revision):
                    data = bundle.read(path)
                    self.assertEqual(data["rows_json"], expected[0])
                    self.assertEqual(data["result_json"], expected[1])
                    metadata = bundle.inspect(path)
                    self.assertEqual(metadata, data["metadata"])
                    self.assertEqual(metadata["evaluation_version"], self.version)
                    self.assertEqual(metadata["evaluation_run_id"], self.run_id)
                    self.assertEqual(metadata["revision"], revision)
                    self.assertEqual(metadata["rows_blob"], expected[2])
                    self.assertEqual(metadata["rows_digest"], expected[3])
                    self.assertEqual(metadata["aggregate_status"], aggregate_status)
                    self.assertEqual(metadata["observed_at"], 60)
                    self.assertLess(metadata["finished_at"], metadata["observed_at"])
                    self.assertTrue(metadata["integrity_verified"])
                    self.assertFalse(metadata["producer_authenticated"])
        self.assertEqual(json.loads(saved[0][1])["aggregate"], self.large_value)
        self.assertIsNone(json.loads(saved[1][1])["aggregate"])
        self.assertEqual(json.loads(saved[2][1])["error"], "合成错误")
        self.assertFalse(self.store.exists())

    def test_no_aggregate_remains_distinct_from_an_aggregate_null(self):
        version, run_id = self.unrelated_run["evaluation"], self.unrelated_run["id"]
        self.edit("UPDATE evaluation_runs SET activity_ended_at=30,sealed_at=40 WHERE id=?", (run_id,))
        bundle.export(self.store, version, run_id, self.archive, revision=1, include_private=True)
        data = bundle.read(self.archive)
        self.assertEqual(data["metadata"]["aggregate_status"], "not_configured")
        self.assertEqual(json.loads(data["result_json"]), {"rows": json.loads(data["rows_json"])})

    def test_preview_scope_private_opt_in_and_no_output_overwrite(self):
        preview = bundle.preview(self.store, self.version, self.run_id, revision=1)
        preview_text = json.dumps(preview, ensure_ascii=False)
        self.assertNotIn(self.large_value["note"], preview_text)
        self.assertNotIn("private-resolution-marker", preview_text)
        with self.assertRaisesRegex(ValueError, "include.private"):
            bundle.export(self.store, self.version, self.run_id, self.archive, revision=1)
        self.assertFalse(self.archive.exists())
        self.export()
        original = self.archive.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export(revision=2)
        self.assertEqual(self.archive.read_bytes(), original)

    def test_export_requires_run_owner_seal_and_a_completed_explicit_revision(self):
        for version, run_id, revision in (
            (self.unrelated_run["evaluation"], self.run_id, 1),
            (self.version, self.unrelated_run["id"], 1),
            (self.version, "absent-run", 1),
            *((self.version, self.run_id, revision) for revision in (True, 0, 4, 2**63)),
        ):
            with self.subTest(version=version, run_id=run_id, revision=revision), self.assertRaises(ValueError):
                bundle.export(self.store, version, run_id, self.archive, revision=revision, include_private=True)
        self.edit("UPDATE evaluation_runs SET sealed_at=NULL WHERE id=?", (self.run_id,))
        with self.assertRaisesRegex(ValueError, "seal"):
            self.export()
        self.edit("UPDATE evaluation_runs SET sealed_at=40 WHERE id=?", (self.run_id,))
        self.edit("""UPDATE evaluation_reports SET result_json=NULL,finished_at=NULL WHERE evaluation_run_id=?
                     AND revision=1""", (self.run_id,))
        with self.assertRaisesRegex(ValueError, "complet|finish|pending"):
            self.export()
        self.assertFalse(self.archive.exists())

    def test_report_rows_digest_and_result_rows_are_checked_before_export(self):
        _, _, _, rows_digest = self.stored_report(1)
        self.edit("UPDATE evaluation_reports SET rows_digest=? WHERE evaluation_run_id=? AND revision=1",
                  ("f" * 64, self.run_id))
        with self.assertRaises(ValueError):
            self.export()
        self.edit("UPDATE evaluation_reports SET rows_digest=?,result_json=? WHERE evaluation_run_id=? AND revision=1",
                  (rows_digest, encode({"aggregate": None, "rows": []}), self.run_id))
        with self.assertRaises(ValueError):
            self.export()
        self.assertFalse(self.archive.exists())

    def test_tamper_rejected_with_unchanged_or_recomputed_zip_checksums(self):
        self.export()

        def change_result(members, _manifest):
            result = json.loads(members["result.json"])
            result["aggregate"] = "tampered-result"
            members["result.json"] = canonical_json_bytes(result)

        for rehash in (False, True):
            with self.subTest(rehash=rehash), self.assertRaises(ValueError):
                bundle.inspect(self.rewrite(transform=change_result, rehash=rehash))

        def change_frozen_rows(members, _manifest):
            rows = json.loads(members["rows.json"])
            rows[0]["participant"] = "different-participant"
            result = json.loads(members["result.json"])
            result["rows"] = rows
            members["rows.json"] = canonical_json_bytes(rows)
            members["result.json"] = canonical_json_bytes(result)

        with self.assertRaises(ValueError):
            bundle.read(self.rewrite(transform=change_frozen_rows, rehash=True))

        def change_revision(_members, manifest):
            manifest["report"]["revision"] = 2

        with self.assertRaises(ValueError):
            bundle.inspect(self.rewrite(transform=change_revision))

    def test_null_report_timestamp_is_rejected_even_with_a_matching_report_digest(self):
        self.export()
        for field in ("allocated_at", "admitted_at", "activity_ended_at", "sealed_at", "triggered_at", "finished_at"):
            def remove_timestamp(_members, manifest):
                manifest["report"][field] = None
                manifest["report_digest"] = request_digest([
                    manifest["format"], manifest["report"], manifest["members"]["rows.json"],
                    manifest["members"]["result.json"],
                ])

            with self.subTest(field=field), self.assertRaises(ValueError):
                bundle.read(self.rewrite(transform=remove_timestamp, rehash=True))

    def test_null_observation_timestamps_are_rejected_even_with_matching_checksums(self):
        self.export()
        for field in ("observed_at", "created_at", "updated_at"):
            def remove_timestamp(members, _manifest):
                observations = json.loads(members["observations.json"])
                record = observations if field == "observed_at" else observations["measurements"]["items"][0]
                record[field] = None
                members["observations.json"] = canonical_json_bytes(observations)

            with self.subTest(field=field), self.assertRaises(ValueError):
                bundle.read(self.rewrite(transform=remove_timestamp, rehash=True))

    def test_one_sided_sealed_measurement_boundaries_are_rejected(self):
        self.export()
        for field in ("start", "end"):
            def remove_boundary(members, _manifest):
                observations = json.loads(members["observations.json"])
                observations["measurements"]["items"][0][field] = None
                members["observations.json"] = canonical_json_bytes(observations)

            with self.subTest(field=field), self.assertRaises(ValueError):
                bundle.read(self.rewrite(transform=remove_boundary, rehash=True))

    def test_directory_input_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "regular ZIP file"):
            bundle.inspect(self.fixture.root)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Requires named pipes")
    def test_fifo_input_is_rejected_without_waiting_for_a_writer(self):
        fifo = self.fixture.root / "archive.fifo"
        os.mkfifo(fifo)
        attempt = subprocess.run([sys.executable, "-m", "optpilot", "evaluation", "bundle", "inspect", str(fifo)],
                                 cwd=self.fixture.root, capture_output=True, timeout=5)
        self.assertEqual(attempt.returncode, 1)
        self.assertIn(b"regular ZIP file", attempt.stderr)

    def test_duplicate_and_unsafe_archive_paths_are_rejected(self):
        self.export()
        traversal = f"{self.fixture.root.name}-traversal"
        unsafe = self.rewrite(transform=lambda members, _: members.update({f"../{traversal}": b"extra"}), rehash=True)
        with self.assertRaises(ValueError):
            bundle.inspect(unsafe)
        self.assertFalse((self.fixture.root.parent / traversal).exists())

        with warnings.catch_warnings(), zipfile.ZipFile(self.archive, "a") as archive:
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("rows.json", b"[]")
        with self.assertRaises(ValueError):
            bundle.inspect(self.archive)

    def test_observations_are_owned_and_exclude_opaque_source_data(self):
        ledger = self.store / "experiments.sqlite3"
        before = ledger.read_bytes()

        @contextmanager
        def guarded_read(store):
            with read_database(store) as db:
                def authorize(action, table, column, _schema, _view):
                    forbidden = {"runtime_json", "resolution_json", "submission_blob", "params_blob", "issues_json"}
                    if action == sqlite3.SQLITE_READ and column in forbidden:
                        return sqlite3.SQLITE_DENY
                    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                db.set_authorizer(authorize)
                yield db

        with patch.object(bundle, "read_database", guarded_read):
            self.export()
        self.assertEqual(ledger.read_bytes(), before)
        data = bundle.read(self.archive)
        self.assertEqual(data["observations"]["measurements"], {"coverage": "complete", "items": [{
            "id": "bundle-measurement", "purpose": "final", "task_instance_version": self.fixture.instance,
            "candidate_version": self.fixture.candidate, "status": "completed", "created_at": 3, "updated_at": 8,
            "start": results_fixture.boundary(9007199254740993, 4),
            "end": results_fixture.boundary(9007199254740996, 7),
        }]})
        self.assertNotIn("bundle-measurement", data["rows_json"].decode("utf-8"))
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "rows.json", "result.json", "observations.json"})
            saved = b"".join(archive.read(name) for name in archive.namelist())
        for private in (b"private-observation-marker", b"private-resolution-marker", b"bundle-connection"):
            self.assertNotIn(private, saved)

    def test_oversized_observation_collection_is_explicitly_omitted(self):
        self.fixture.measurement("second-measurement", connection="bundle-connection")
        with patch.object(bundle, "_MEASUREMENT_LIMIT", 1):
            self.export()
        self.assertEqual(bundle.read(self.archive)["observations"]["measurements"],
                         {"coverage": "limit_exceeded", "items": []})

    def test_over_limit_report_fails_without_leaving_an_archive(self):
        rows, result, _, _ = self.stored_report(1)
        for member, size in (("rows.json", len(rows)), ("result.json", len(result))):
            with self.subTest(member=member), patch.dict(bundle._PAYLOAD_LIMITS, {member: size - 1}):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    self.export()
                self.assertFalse(self.archive.exists())

    def test_cli_preview_export_and_offline_inspect_show(self):
        def invoke(*arguments):
            return subprocess.run([sys.executable, "-m", "optpilot", "evaluation", "bundle", *map(str, arguments)],
                                  cwd=self.fixture.root, check=True, capture_output=True).stdout

        selected = ("--store", self.store, "--evaluation-version", self.version, "--run-id", self.run_id,
                    "--revision", "1")
        self.assertEqual(json.loads(invoke("preview", *selected))["revision"], 1)
        invoke("export", self.archive, *selected, "--include-private")
        rows, result, rows_blob, rows_digest = self.stored_report(1)
        self.assertEqual(rows_blob, str(BlobRef.from_bytes(rows)))
        self.assertEqual(rows_digest, request_digest(json.loads(rows)))
        self.store.rename(self.fixture.root / "moved-store")
        self.assertEqual(json.loads(invoke("inspect", self.archive))["rows_blob"], rows_blob)
        self.assertEqual(invoke("show", self.archive), result)


if __name__ == "__main__":
    unittest.main()
