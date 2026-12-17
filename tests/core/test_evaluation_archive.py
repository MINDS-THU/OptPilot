"""Restored Evaluation archives preserve both verified evidence files offline."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_evaluation_runtime_bundle as runtime_fixture

from optpilot import evaluation_archive, evaluation_report_bundle, evaluation_runtime_bundle, evaluation_runtime_shards
from optpilot._content_identity import canonical_json_bytes, request_digest
from optpilot._evaluation_results import trigger_report
from optpilot._experiment_store import encode


class EvaluationArchiveTests(unittest.TestCase):
    report_capture = 1760000020
    runtime_capture = 1760000030

    def setUp(self):
        self.runtime_fixture = fixture = runtime_fixture.RuntimeBundleTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store = fixture.store
        self.root = fixture.fixture.root
        self.version = fixture.version
        self.report_path, self.runtime_path = self.root / "report.zip", fixture.path
        self.destination = self.root / "restored"
        fixture.fixture.edit("""UPDATE evaluation_measurements SET status='failed',start_json=NULL
                             WHERE evaluation_run_id='a'""")
        trigger_report(self.store, "a", at=8)
        with patch("optpilot.evaluation_report_bundle.time.time", return_value=self.report_capture):
            evaluation_report_bundle.export(self.store, self.version, "a", self.report_path, revision=1,
                                            include_private=True)
        with patch("optpilot.evaluation_runtime_bundle.time.time", return_value=self.runtime_capture):
            fixture.export()

    def restore(self):
        return evaluation_archive.restore(self.report_path, self.runtime_path, self.destination)

    def test_restores_and_reopens_exact_evidence_without_original_sources(self):
        report, runtime = self.report_path.read_bytes(), self.runtime_path.read_bytes()
        source_ledger = self.store / "experiments.sqlite3"
        ledger = source_ledger.read_bytes()
        expected_report = evaluation_report_bundle.read(self.report_path)
        expected_runtime = evaluation_runtime_bundle.read(self.runtime_path)
        with patch("optpilot._experiment_store.sqlite3.connect", side_effect=AssertionError("restore opened ledger")), \
                patch("subprocess.Popen", side_effect=AssertionError("restore ran a process")):
            restored = self.restore()
        self.assertEqual(source_ledger.read_bytes(), ledger)
        self.assertEqual(set(path.name for path in self.destination.iterdir()), {"report.zip", "runtime.zip", "manifest.json"})
        self.assertEqual((self.destination / "report.zip").read_bytes(), report)
        self.assertEqual((self.destination / "runtime.zip").read_bytes(), runtime)
        self.assertEqual(restored["report"]["observed_at"], self.report_capture)
        self.assertEqual(restored["runtime"]["observed_at"], self.runtime_capture)
        self.assertEqual(restored["access"], "offline")
        self.assertEqual(restored["runtime_omitted_counts"]["shared_executions"], 1)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode) & 0o077, 0)
            for entry in self.destination.iterdir():
                self.assertEqual(stat.S_IMODE(entry.stat().st_mode) & 0o077, 0)

        self.store.rename(self.root / "removed-source-store")
        self.report_path.unlink()
        self.runtime_path.unlink()
        moved = self.destination.rename(self.root / "moved")
        result = evaluation_archive.read(moved)
        self.assertEqual(result["report"], expected_report)
        self.assertEqual(result["runtime"], expected_runtime)
        self.assertEqual(evaluation_archive.inspect(moved), result["metadata"])
        self.assertFalse((moved / "experiments.sqlite3").exists())

    def test_rejects_bundles_for_different_runs_or_lifecycle_timestamps(self):
        fixture = self.runtime_fixture.fixture
        fixture.edit("UPDATE evaluation_calls SET state_json=? WHERE call_id='call-b'", (encode({
            "call_id": "call-b", "status": "succeeded", "uncertainty": False, "uncertain_about": [],
            "result_status": "available", "result": None,
        }),))
        for changed_run in ("b", "a"):
            with self.subTest(run=changed_run):
                self.runtime_path.unlink(missing_ok=True)
                fixture.edit("UPDATE evaluation_runs SET activity_ended_at=10,sealed_at=12 WHERE id=?", (changed_run,))
                evaluation_runtime_bundle.export(self.store, self.version, changed_run, self.runtime_path,
                                                 include_private=True)
                with self.assertRaisesRegex(ValueError, "same sealed Evaluation run"):
                    self.restore()
                self.assertFalse(self.destination.exists())

    def test_rejects_member_modification_and_manifest_rebind(self):
        self.restore()
        runtime = self.destination / "runtime.zip"
        original = runtime.read_bytes()
        runtime.write_bytes(original + b"extra")
        with self.assertRaisesRegex(ValueError, "checksum"):
            evaluation_archive.inspect(self.destination)
        runtime.write_bytes(original)
        file = self.destination / "manifest.json"
        manifest = json.loads(file.read_bytes())
        manifest["report"]["revision"] = 2
        del manifest["archive_digest"]
        manifest["archive_digest"] = request_digest(manifest)
        file.write_bytes(canonical_json_bytes(manifest))
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            evaluation_archive.inspect(self.destination)

    def test_publication_failure_leaves_no_partial_destination(self):
        original_link = os.link

        def fail_before_manifest(source, destination):
            if Path(source).name == "manifest.json":
                with self.assertRaises(FileNotFoundError):
                    evaluation_archive.inspect(self.destination)
                raise OSError("injected manifest publication failure")
            return original_link(source, destination)

        with patch("optpilot.evaluation_archive.os.link", side_effect=fail_before_manifest):
            with self.assertRaisesRegex(OSError, "injected"):
                self.restore()
        self.assertFalse(self.destination.exists())
        self.assertFalse(any(self.root.glob(".optpilot-evaluation-archive-*")))

    def test_existing_destination_and_concurrent_restore_never_replace(self):
        def attempt():
            try:
                return self.restore()["archive_digest"]
            except FileExistsError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(outcomes.count(None), 1)
        before = (self.destination / "manifest.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.restore()
        self.assertEqual((self.destination / "manifest.json").read_bytes(), before)
        self.assertIn(evaluation_archive.inspect(self.destination)["archive_digest"], outcomes)

    def test_restore_fences_oversized_and_nonregular_files_before_publication(self):
        with patch.object(evaluation_runtime_bundle, "_ZIP_LIMIT", 1):
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.restore()
        with self.assertRaisesRegex(ValueError, "regular file"):
            evaluation_archive.restore(self.root, self.runtime_path, self.destination)
        self.assertFalse(self.destination.exists())

    def test_sharded_restore_reopens_exact_members_and_fences_tampering(self):
        shards = self.root / "shards"
        evaluation_runtime_shards.export(self.store, self.version, "a", shards, include_private=True)
        exact_members = {path.name: path.read_bytes() for path in shards.iterdir()}
        expected_report = evaluation_report_bundle.read(self.report_path)["result_json"]
        record = evaluation_archive.restore(self.report_path, shards, self.destination)
        self.assertEqual(record["format"], evaluation_archive.SHARDED_FORMAT)
        self.assertEqual([entry["number"] for entry in record["runtime_shards"]], [1, 2])
        for path in shards.iterdir():
            path.unlink()
        shards.rmdir()
        self.report_path.unlink()
        self.store.rename(self.root / "removed-ledger")
        moved = self.destination.rename(self.root / "moved")

        def command(*args):
            return subprocess.run(
                [sys.executable, "-m", "optpilot", "evaluation", "archive", *map(str, args)],
                cwd=self.root, check=True, capture_output=True,
            ).stdout

        self.assertEqual(command("show", moved, "--section", "report"), expected_report)
        self.assertEqual(command("show", moved, "--section", "runtime", "--shard", 1), exact_members["shard-0001.json"])
        self.assertEqual(command("show", moved, "--section", "runtime", "--shard", 2), exact_members["shard-0002.json"])
        self.assertEqual(json.loads(command("inspect", moved))["archive_digest"], record["archive_digest"])
        restored_shards = moved / "runtime-shards"
        self.assertEqual({path.name: path.read_bytes() for path in restored_shards.iterdir()}, exact_members)
        changed = restored_shards / "shard-0002.json"
        changed.write_bytes(b"x" + exact_members[changed.name][1:])
        with self.assertRaisesRegex(ValueError, "checksum"):
            evaluation_archive.read(moved, shard=1)

    def test_cli_restores_and_shows_both_sections_offline(self):
        def command(*args):
            return subprocess.run(
                [sys.executable, "-m", "optpilot", "evaluation", "archive", *map(str, args)],
                cwd=self.root, check=True, capture_output=True,
            ).stdout

        record = json.loads(command("restore", "--report", self.report_path, "--runtime", self.runtime_path,
                                    "--destination", self.destination))
        expected_report = evaluation_report_bundle.read(self.report_path)["result_json"]
        expected_runtime = evaluation_runtime_bundle.read(self.runtime_path)["evidence_json"]
        self.report_path.unlink()
        self.runtime_path.unlink()
        self.store.rename(self.root / "removed-ledger")
        self.assertEqual(json.loads(command("inspect", self.destination))["archive_digest"], record["archive_digest"])
        self.assertEqual(command("show", self.destination, "--section", "report"), expected_report)
        self.assertEqual(command("show", self.destination, "--section", "runtime"), expected_runtime)
