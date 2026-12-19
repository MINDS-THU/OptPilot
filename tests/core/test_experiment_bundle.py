"""Portable runs keep frozen evidence and restore data without executing source."""

from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

from optpilot import experiment, experiment_bundle as bundle
from optpilot.comparison_report import comparison, html_report
from optpilot.external_results import import_report
from optpilot._experiment_store import database, transaction, put_trial_replay
from optpilot.cli import main
from optpilot.realm.refs import request_digest
from tests.core._manifest_study_fixture import copy_project, run_comparison


class ExperimentBundleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.root / "registry")})
        environment.start()
        self.addCleanup(environment.stop)
        self.project = copy_project(self.root / "source")
        import yaml

        manifest = self.project / "optpilot.experiment.yaml"
        values = yaml.safe_load(manifest.read_text())
        values["instances"][0].setdefault("private", {})["sentinel"] = "private-sentinel"
        manifest.write_text(yaml.safe_dump(values))
        self.result = run_comparison(self.project)
        self.assertEqual(self.result["state"], "succeeded")
        self.store = self.project / ".optpilot/experiments"
        self.archive = self.root / "comparison.optpilot.zip"

    def export(self):
        return bundle.export(self.store, self.result["id"], self.archive, include_private=True)

    def changed_archive(self, change, name="changed.zip"):
        if not self.archive.exists():
            self.export()
        with zipfile.ZipFile(self.archive) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(members.pop("manifest.json"))
        change(members, manifest)
        manifest["members"] = {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in members.items()
        }
        output = self.root / name
        with zipfile.ZipFile(output, "w") as archive:
            for name, data in members.items():
                archive.writestr(name, data)
            archive.writestr("manifest.json", json.dumps(manifest))
        return output

    def assert_invalid_records(self, change, message, name="changed.zip"):
        def tamper(members, manifest):
            records = json.loads(members["records.json"])
            change(records)
            members["records.json"] = json.dumps(records).encode()

        path = self.changed_archive(tamper, name)
        with self.assertRaisesRegex(ValueError, message):
            bundle.inspect(path)
        destination = self.root / "rejected"
        with self.assertRaises(ValueError):
            bundle.restore(path, destination)
        self.assertFalse(destination.exists())

    def imported_run(self):
        observed = self.result["trials"][0]
        report = {
            "format": "optpilot.results.v1",
            "source": "bundle-test",
            "jobId": "external-job",
            "state": "succeeded",
            "summary": {"note": "External observations without seed or repetition."},
            "trials": [
                {
                    "id": "external-trial",
                    "candidate": "candidate",
                    "instance": "instance",
                    "state": "succeeded",
                    "metrics": observed["metrics"],
                    "evidence": ["arbitrary", {"nested": "user content"}],
                    "attempts": [
                        {
                            "id": "external-attempt",
                            "state": "succeeded",
                            "metrics": observed["metrics"],
                            "error": {"providerDetails": ["retained opaque JSON"]},
                        }
                    ],
                }
            ],
        }
        imported = import_report(
            self.store,
            self.result["reviewId"],
            report,
            {
                "candidates": {"candidate": observed["candidateVersionId"]},
                "instances": {"instance": observed["instanceVersionId"]},
            },
        )
        self.result = experiment.detail(self.store, imported["runId"])

    def test_replays_after_original_project_is_deleted_and_keeps_only_the_selected_run(self):
        trial_id = self.result["trials"][0]["id"]
        with database(self.store) as db, transaction(db):
            put_trial_replay(db, trial_id, ("example-trace", b'{"observed": [1,2,3]}'))
        self.result = experiment.detail(self.store, self.result["id"])
        (self.project / "word_count.py").write_text("raise RuntimeError('new version must not execute')")
        unrelated = run_comparison(self.project, "unrelated-comparison")
        self.assertNotEqual(unrelated["id"], self.result["id"])
        self.export()
        shutil.rmtree(self.project)
        recovered = self.root / "recovered"
        with patch.object(
            experiment, "execute", side_effect=AssertionError("restore must never execute source")
        ):
            inspected = bundle.inspect(self.archive)
            restored = bundle.restore(self.archive, recovered)
        self.assertTrue(inspected["verified"])
        self.assertTrue(inspected["integrityVerified"])
        self.assertFalse(inspected["producerAuthenticated"])
        self.assertIn("do not authenticate", inspected["note"])
        self.assertFalse(restored["executed"])
        with database(recovered) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT bytes FROM trial_replays WHERE trial=?", (trial_id,)).fetchone()[0],
                b'{"observed": [1,2,3]}',
            )
        saved = experiment.detail(recovered, self.result["id"])
        self.assertEqual(saved["aggregates"], self.result["aggregates"])
        self.assertEqual(saved["trials"], self.result["trials"])
        replayed = experiment.execute(recovered, restored["reviewId"], "portable-replay")
        self.assertEqual(replayed["state"], "succeeded", replayed.get("error"))
        self.assertEqual(replayed["usedVersionIds"], self.result["usedVersionIds"])
        self.assertEqual(replayed["aggregates"], self.result["aggregates"])

    def test_preview_excludes_private_values_and_export_requires_explicit_opt_in(self):
        preview = bundle.preview(self.store, self.result["id"])
        self.assertEqual(preview["privateInstances"], 5)
        self.assertNotIn("private-sentinel", json.dumps(preview))
        self.assertIn("word_count.py", preview["files"])
        with self.assertRaisesRegex(ValueError, "include-private"):
            bundle.export(self.store, self.result["id"], self.archive)
        self.assertFalse(self.archive.exists())
        self.export()
        if os.name == "posix":
            self.assertEqual(self.archive.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(self.archive) as archive:
            self.assertIn("private-sentinel", archive.read("records.json").decode())

    def test_no_overwrite_no_merge_and_no_export_of_an_active_run(self):
        self.export()
        original = self.archive.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.archive.read_bytes(), original)
        destination = self.root / "existing"
        destination.mkdir()
        (destination / "keep.txt").write_text("unchanged")
        with self.assertRaises(FileExistsError):
            bundle.restore(self.archive, destination)
        self.assertEqual((destination / "keep.txt").read_text(), "unchanged")
        experiment.admit(self.store, self.result["reviewId"], "queued-run")
        with self.assertRaisesRegex(ValueError, "terminal"):
            bundle.export(self.store, "queued-run", self.root / "queued.zip", include_private=True)
        self.assertFalse((self.root / "queued.zip").exists())

    def test_tampered_bytes_rejected_even_when_outer_checksums_are_recomputed(self):
        def tamper(members, manifest):
            key = next(name for name in members if name.startswith("blobs/"))
            members[key] = b"tampered source"

        path = self.changed_archive(tamper)
        with self.assertRaisesRegex(ValueError, "identity"):
            bundle.inspect(path)
        with self.assertRaises(ValueError):
            bundle.restore(path, self.root / "no-output")
        self.assertFalse((self.root / "no-output").exists())

    def test_traversal_member_is_not_extracted(self):
        path = self.changed_archive(lambda members, manifest: members.update({"../outside.txt": b"unsafe"}))
        with self.assertRaisesRegex(ValueError, "Unexpected ZIP"):
            bundle.restore(path, self.root / "no-output")
        self.assertFalse((self.root / "outside.txt").exists())
        self.assertFalse((self.root / "no-output").exists())

    def test_traversal_in_a_rehashed_saved_spec_is_rejected(self):
        def tamper(members, manifest):
            records = json.loads(members["records.json"])
            row = next(row for row in records["versions"] if json.loads(row["spec"])["fileRefs"])
            spec = json.loads(row["spec"])
            ref = next(iter(spec["fileRefs"].values()))
            spec["fileRefs"] = {"../outside.py": ref}
            row["spec"] = json.dumps(spec)
            row["id"] = "v-" + request_digest(spec)
            members["records.json"] = json.dumps(records).encode()

        path = self.changed_archive(tamper)
        with self.assertRaisesRegex(ValueError, "relative project file"):
            bundle.restore(path, self.root / "no-output")
        self.assertFalse((self.root / "no-output").exists())

    def test_future_schema_and_unrecognized_tables_are_rejected(self):
        path = self.changed_archive(lambda members, manifest: manifest.update(schemaVersion=999))
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            bundle.inspect(path)
        with zipfile.ZipFile(self.archive) as archive:
            records = json.loads(archive.read("records.json"))
        records["_optpilot_migrations"] = []
        with self.assertRaisesRegex(ValueError, "Unexpected portable"):
            bundle._validate_records(records)

    def test_duplicate_zip_members_and_oversized_archives_are_rejected(self):
        self.export()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.archive, "a") as archive:
                archive.writestr("records.json", "{}")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            bundle.inspect(self.archive)
        self.archive.unlink()
        self.export()
        with patch.object(bundle, "MAX_TOTAL_BYTES", 100):
            with self.assertRaisesRegex(ValueError, "size limit"):
                bundle.inspect(self.archive)

    def test_invalid_restore_rolls_back_its_new_directory(self):
        def tamper(members, manifest):
            records = json.loads(members["records.json"])
            records["runs"][0]["unexpected"] = "not a real column"
            members["records.json"] = json.dumps(records).encode()

        path = self.changed_archive(tamper)
        with self.assertRaisesRegex(ValueError, "Unexpected columns"):
            bundle.restore(path, self.root / "no-output")
        self.assertFalse((self.root / "no-output").exists())

    def test_rehashed_native_metrics_must_be_finite_numbers(self):
        for score in ("not-a-number", True, None, [], {}, float("inf"), float("nan")):
            with self.subTest(score=score):

                def change(records):
                    row = records["trials"][0]
                    trial = json.loads(row["spec"])
                    trial["metrics"] = {"reciprocal_rank": score}
                    row["spec"] = json.dumps(trial)

                self.assert_invalid_records(change, "finite|Nonfinite")

        def overflow(records):
            row = records["trials"][0]
            trial = json.loads(row["spec"])
            trial["metrics"] = {"reciprocal_rank": 1e300}
            row["spec"] = json.dumps(trial).replace("1e+300", "1e400")

        self.assert_invalid_records(overflow, "Nonfinite")

    def test_rehashed_native_attempts_and_states_are_validated_before_restore(self):
        cases = [
            ({"attempts": {}}, "attempts"),
            ({"attempts": ["not an object"]}, "attempt"),
            ({"attempts": [{"state": "succeeded", "metrics": {"score": "bad"}}]}, "finite"),
            ({"attempts": [{"state": "succeeded", "runtimeReceipt": []}]}, "receipt"),
            ({"attempts": [{"state": "invented"}]}, "state"),
            ({"state": ["succeeded"]}, "state"),
            ({"metrics": []}, "metrics"),
            ({"usedVersionIds": "not an array"}, "inputs"),
        ]
        for updates, message in cases:
            with self.subTest(updates=updates):

                def change(records):
                    row = records["trials"][0]
                    trial = json.loads(row["spec"])
                    trial.update(updates)
                    row["spec"] = json.dumps(trial)

                self.assert_invalid_records(change, message)

    def test_imported_trial_roundtrip_preserves_absent_optional_coordinates(self):
        self.imported_run()
        self.export()
        self.assertFalse(bundle.inspect(self.archive)["producerAuthenticated"])
        destination = self.root / "imported-restored"
        bundle.restore(self.archive, destination)
        result = experiment.detail(destination, self.result["id"])
        self.assertEqual(result["trials"], self.result["trials"])
        self.assertEqual(result["aggregates"], self.result["aggregates"])
        self.assertNotIn("seed", result["trials"][0])
        self.assertNotIn("repetition", result["trials"][0])
        self.assertEqual(len(experiment.graph(destination)["runs"]), 1)
        report = comparison(destination, self.result["id"], include_evidence=True)
        self.assertEqual(report["matchedComparisons"]["scoredTrialsWithoutPairingCoordinates"], 1)
        self.assertIn("External observations", html_report(report))

    def test_historical_native_trials_do_not_require_runtime_receipts(self):
        def remove_observation(records):
            for row in records["trials"]:
                trial = json.loads(row["spec"])
                trial.pop("seed", None)
                for attempt in trial["attempts"]:
                    attempt.pop("runtimeReceipt", None)
                row["spec"] = json.dumps(trial)

        def change(members, manifest):
            records = json.loads(members["records.json"])
            remove_observation(records)
            members["records.json"] = json.dumps(records).encode()

        path = self.changed_archive(change)
        destination = self.root / "historical-restored"
        bundle.restore(path, destination)
        report = comparison(destination, self.result["id"])
        self.assertEqual(report["runtime"]["attemptsWithoutReceipt"], 10)
        self.assertEqual(report["aggregates"], self.result["aggregates"])

    def test_rehashed_imported_metrics_attempts_and_metadata_are_rejected(self):
        self.imported_run()
        for updates, message in [
            ({"metrics": {"reciprocal_rank": "bad"}}, "finite"),
            ({"attempts": [{"state": "succeeded", "metrics": {"score": True}}]}, "finite"),
            ({"attempts": [False]}, "attempt"),
            ({"state": "running"}, "state"),
        ]:
            with self.subTest(updates=updates):

                def change(records):
                    row = records["external_trials"][0]
                    trial = json.loads(row["spec"])
                    trial.update(updates)
                    row["spec"] = json.dumps(trial)

                self.assert_invalid_records(change, message)

        for field in ("external", "usedVersionIds"):
            with self.subTest(field=field):

                def change(records):
                    row = records["external_reports"][0]
                    metadata = json.loads(row["metadata"])
                    metadata[field] = "not a container"
                    row["metadata"] = json.dumps(metadata)

                self.assert_invalid_records(change, "External")

    def test_rehashed_record_scalars_and_resource_containers_are_rejected(self):
        self.assert_invalid_records(lambda records: records["runs"][0].update(created=[]), "runs.created")
        self.assert_invalid_records(lambda records: records["runs"][0].update(generator_used=4), "flag")
        self.assert_invalid_records(
            lambda records: records["resource_run_plans"][0].update(spec="[]"), "Resource record"
        )
        self.assert_invalid_records(
            lambda records: records["resource_activities"][0].update(settlement="not JSON"), ""
        )

    def test_cli_bundle_preview_export_inspect_and_restore(self):
        def cli(*args):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["experiment", *args]), 0)
            return json.loads(output.getvalue())

        result = cli("bundle-preview", self.result["id"], "--store", str(self.store))
        self.assertEqual(result["trials"], 10)
        cli(
            "bundle",
            self.result["id"],
            "--store",
            str(self.store),
            "--output",
            str(self.archive),
            "--include-private",
        )
        self.assertTrue(cli("bundle-inspect", str(self.archive))["verified"])
        restored = cli("bundle-restore", str(self.archive), "--destination", str(self.root / "restored"))
        self.assertFalse(restored["executed"])


if __name__ == "__main__":
    unittest.main()
