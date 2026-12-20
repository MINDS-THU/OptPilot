"""Portable definitions retain provenance and reject untrusted archive content."""

from copy import deepcopy
from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

from optpilot import definition_bundle as bundle
from optpilot._content_identity import request_digest
from optpilot._experiment_store import database, encode, persist_version, transaction
from optpilot.cli import main
from optpilot.definition_resources import freeze_directory, freeze_file, materialize_resource, read_directory, read_file
from optpilot.definition_store import definition_dependency_inventory, read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


class DefinitionBundleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.target = self.root / "target"
        self.archive = self.root / "definitions.zip"
        source = self.root / "source"
        source.mkdir()
        (source / "empty").mkdir()
        (source / "entry.py").write_text(f"from pathlib import Path; Path({str(self.root / 'executed')!r}).touch()\n")
        (source / "entry.py").chmod(0o755)
        self.source = freeze_directory(self.store, source)
        self.program = {"source": self.source, "command": ["python", "entry.py"], "options_schema": {"type": "null"}}
        interface = document("EnvironmentInterface", {"operations": {}, "events": {}})
        self.base = register_definition(self.store, interface, artifact_id="interface")["ref"]
        interface["spec"]["events"] = {"ready": {"schema": {"type": "null"}}}
        self.revision = register_definition(self.store, interface, artifact_id="interface", base_version=self.base,
                                            summary="Add readiness")["ref"]
        self.environment = document("Environment", {"environment_interface": self.revision,
            "implementation": self.program, "mode": "create", "config": None, "backends": {}})
        self.ref = register_definition(self.store, self.environment, artifact_id="world")["ref"]
        extra = self.root / "unrelated"
        extra.write_text("not part of the archive")
        self.unrelated = freeze_file(self.store, extra)
        with database(self.store) as db, transaction(db):
            persist_version(db, {"id": "legacy", "name": "old", "kind": "environment", "dependencies": []})

    def export(self):
        return bundle.export(self.store, [self.ref], self.archive)

    def changed(self, change, *, checksums=True, name="changed.zip"):
        if not self.archive.exists():
            self.export()
        with zipfile.ZipFile(self.archive) as source:
            payloads = {name: source.read(name) for name in source.namelist()}
        manifest = json.loads(payloads.pop("manifest.json"))
        records = json.loads(payloads["records.json"])
        change(payloads, manifest, records)
        payloads["records.json"] = encode(records).encode()
        if checksums:
            manifest["members"] = {name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                                   for name, data in payloads.items()}
        target = self.root / name
        with zipfile.ZipFile(target, "w") as archive:
            for name, data in payloads.items():
                archive.writestr(name, data)
            archive.writestr("manifest.json", encode(manifest))
        return target

    def assert_rejected(self, path, message):
        with self.assertRaisesRegex(ValueError, message):
            bundle.inspect(path)
        with self.assertRaises(ValueError):
            bundle.import_bundle(path, self.target)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.root / "executed").exists())

    def counts(self, store):
        with database(store) as db:
            return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("versions", "version_derivations", "blobs", "evaluation_runs", "runs")}

    def test_roundtrip_is_nonexecuting_exact_and_idempotent(self):
        expected = [read_definition(self.store, ref) for ref in (self.base, self.revision, self.ref)]
        self.export()
        with patch("subprocess.Popen", side_effect=AssertionError("bundle must not execute source")):
            inspection = bundle.inspect(self.archive)
            self.assertEqual(inspection["versions"], 3)
            self.assertTrue(inspection["integrity_verified"])
            self.assertFalse(inspection["producer_authenticated"])
            result = bundle.import_bundle(self.archive, self.target)
            self.assertFalse(result["executed"])
            before = self.counts(self.target)
            bundle.import_bundle(self.archive, self.target)
            self.assertEqual(self.counts(self.target), before)
        self.assertEqual(before, {"versions": 3, "version_derivations": 1, "blobs": 2, "evaluation_runs": 0, "runs": 0})
        self.assertEqual([read_definition(self.target, ref) for ref in (self.base, self.revision, self.ref)], expected)
        copied = materialize_resource(self.target, self.source, self.root / "copy", writable=True)
        self.assertEqual((copied / "entry.py").read_bytes(), (self.root / "source/entry.py").read_bytes())
        self.assertTrue((copied / "empty").is_dir())
        if os.name == "posix":
            self.assertEqual((copied / "entry.py").stat().st_mode & 0o777, 0o755)
            self.assertEqual(self.archive.stat().st_mode & 0o777, 0o600)
        again = self.root / "again.zip"
        bundle.export(self.target, [self.ref], again)
        with zipfile.ZipFile(self.archive) as first, zipfile.ZipFile(again) as second:
            self.assertEqual({name: first.read(name) for name in first.namelist()}, {name: second.read(name) for name in second.namelist()})

    def test_output_is_not_overwritten(self):
        self.export()
        original = self.archive.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.archive.read_bytes(), original)

    def test_generator_and_suite_roundtrip_include_transitive_resources_instances_and_base(self):
        def save(kind, spec, artifact_id, **kwargs):
            return register_definition(self.store, document(kind, spec), artifact_id=artifact_id, **kwargs)["ref"]

        interface = save("EnvironmentInterface", {"operations": {
            "act": {"arguments_schema": True, "result_schema": True, "call_mode": "proactive"},
        }, "events": {}}, "suite-interface")
        function = {"source": self.source, "command": ["python", "entry.py"]}
        projection = {"sources": {}, "project": function, "schema": {"type": "null"}}
        task = save("Task", {
            "environment_interface": interface, "parameters": {"type": "null"},
            "decisions": {"action": {"operations": ["act"], "arguments_scope": function,
                "value_schema": True, "call_mode": "proactive", "observe": projection}},
            "context": projection, "score": {"sources": {}, "compute": function,
                "schema": {"type": "null"}, "interpretation": {"objectives": {}, "constraints": []}},
        }, "suite-task")
        instance = save("TaskInstance", {"task": task, "parameters": None,
            "background": {"prepare": [], "checks": [], "programs": {}}}, "suite-instance")
        suite = save("TaskSuite", {"name": "Transfer suite", "instances": [instance]}, "suite")
        generator_spec = {"program": deepcopy(self.program), "options": None}
        base = save("CandidateGenerator", generator_spec, "generator")
        generator_spec["program"]["command"].append("--revised")
        generator = save("CandidateGenerator", generator_spec, "generator", base_version=base, summary="Revise command")
        expected = {ref: read_definition(self.store, ref) for ref in (interface, task, instance, suite, base, generator)}
        roots = [generator, suite]
        generator_resources = definition_dependency_inventory(self.store, [generator])["resources"]
        self.assertIn(self.source, generator_resources)
        child = next(entry["blob"] for entry in read_directory(self.store, self.source)["entries"] if entry["kind"] == "file")
        self.assertIn({"class": "File", "ref": child}, generator_resources)
        with patch("subprocess.Popen", side_effect=AssertionError("bundle must not execute source")):
            bundle.export(self.store, roots, self.archive)
            self.assertEqual(bundle.inspect(self.archive)["versions"], 6)
            bundle.import_bundle(self.archive, self.target)
        restored = definition_dependency_inventory(self.target, roots)
        self.assertEqual(set(restored["versions"]), set(expected))
        self.assertEqual(restored["resources"], generator_resources)
        self.assertEqual({ref: read_definition(self.target, ref) for ref in expected}, expected)
        self.assertEqual(read_definition(self.target, generator)["derivation"]["base"], base)
        self.assertEqual(read_file(self.target, {"class": "File", "ref": child}), (self.root / "source/entry.py").read_bytes())
        self.assertFalse((self.root / "executed").exists())

    def test_cli_export_inspect_and_import(self):
        commands = [
            ["export", str(self.archive), "--store", str(self.store), "--root", self.ref, "--root", self.base],
            ["inspect", str(self.archive)],
            ["import", str(self.archive), "--store", str(self.target)],
        ]
        for arguments in commands:
            with self.subTest(command=arguments[0]), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["definition", "bundle", *arguments]), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["roots"], sorted([self.ref, self.base]))
                self.assertEqual(result["format"], bundle.FORMAT)
                self.assertTrue(result["integrity_verified"])
                self.assertFalse(result["executed"])
        self.assertEqual(read_definition(self.target, self.ref), read_definition(self.store, self.ref))
        self.assertFalse((self.root / "executed").exists())

    def test_changed_blob_rejected_even_with_recomputed_zip_checksums(self):
        def change(payloads, manifest, records):
            member = next(row["member"] for row in records["resources"] if row["class"] == "File")
            payloads[member] = b"replaced"
        self.assert_rejected(self.changed(change), "identity")

    def test_checksum_missing_content_and_extra_runtime_records_rejected(self):
        changes = [
            (lambda p, m, r: p.update({"resources/blob-" + "0" * 64 + ".bin": b"unreferenced"}), "unreferenced"),
            (lambda p, m, r: r.update({"evaluation_runs": []}), "record inventory"),
            (lambda p, m, r: p.pop(r["resources"][0]["member"]), "unreferenced"),
            (lambda p, m, r: r["versions"].append(deepcopy(r["versions"][0])), "Duplicate"),
        ]
        for index, (change, message) in enumerate(changes):
            with self.subTest(index=index):
                self.assert_rejected(self.changed(change, name=f"changed-{index}.zip"), message)
        self.assert_rejected(self.changed(lambda p, m, r: r["versions"][0].update(revision=100), checksums=False), "checksum")

    def test_paths_links_duplicate_members_and_decompression_quotas(self):
        self.assert_rejected(self.changed(lambda p, m, r: p.update({"../escape": b"x"})), "Unexpected ZIP")
        self.assertFalse((self.root / "escape").exists())
        self.export_if_needed()
        for name, attrs in (("link", 0o120777 << 16), ("fifo", 0o010600 << 16)):
            with zipfile.ZipFile(self.archive) as source, zipfile.ZipFile(self.root / f"{name}.zip", "w") as archive:
                for member in source.infolist():
                    member.external_attr = attrs if member.filename == "records.json" else member.external_attr
                    archive.writestr(member, source.read(member.filename))
            self.assert_rejected(self.root / f"{name}.zip", "special files")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.archive, "a") as archive:
                archive.writestr("records.json", "{}")
        self.assert_rejected(self.archive, "Duplicate")

    def export_if_needed(self):
        if not self.archive.exists():
            self.export()

    def test_decompressed_size_and_member_quotas(self):
        self.export()
        for limit in ("MAX_TOTAL_BYTES", "MAX_MEMBER_BYTES", "MAX_RECORD_BYTES", "MAX_MEMBERS"):
            with self.subTest(limit=limit), patch.object(bundle, limit, 1):
                self.assert_rejected(self.archive, "limit|excessive")

    def test_invalid_deflate_and_nul_truncated_names_are_rejected(self):
        self.export()
        raw = bytearray(self.archive.read_bytes())
        with zipfile.ZipFile(self.archive) as archive:
            entry = archive.getinfo("records.json")
        name_size, extra_size = struct.unpack_from("<HH", raw, entry.header_offset + 26)
        start = entry.header_offset + 30 + name_size + extra_size
        raw[start:start + entry.compress_size] = b"\xff" * entry.compress_size
        corrupt = self.root / "invalid-deflate.zip"
        corrupt.write_bytes(raw)
        self.assert_rejected(corrupt, "Malformed|CRC")
        nul = self.root / "nul-name.zip"
        nul.write_bytes(self.archive.read_bytes().replace(b"records.json", b"records\x00json"))
        self.assert_rejected(nul, "Unexpected ZIP")

    def test_unsafe_directory_manifest_is_rejected_before_publication(self):
        def change(payloads, manifest, records):
            resource = next(row for row in records["resources"] if row["class"] == "Directory")
            data = json.loads(payloads[resource["member"]])
            data["entries"][-1]["path"] = "../escape"
            payloads[resource["member"]] = encode(data).encode()
        self.assert_rejected(self.changed(change), "path|relative")

    def test_unknown_formats_and_runtime_settings_are_explicit_errors(self):
        self.assert_rejected(self.changed(lambda p, m, r: m.update(format="optpilot.definition-bundle.v999")), "Unsupported")
        runtime = document("RuntimeSettings", {"backends": {}, "participants": {}})
        def change(payloads, manifest, records):
            row = next(item for item in records["versions"] if item["ref"] == self.ref)
            row["record"].update(kind="RuntimeSettings", document=runtime)
            row["ref"] = "v-" + request_digest(row["record"])
            manifest["roots"] = [row["ref"]]
        self.assert_rejected(self.changed(change), "kind|definition")

    def test_nonempty_formal_credential_maps_cannot_be_exported_or_imported(self):
        environment = deepcopy(self.environment)
        environment["spec"]["backends"] = {"test": {"adapter": self.program, "config": None, "credentials": {"token": "credential-id"}}}
        ref = register_definition(self.store, environment, artifact_id="credentials")["ref"]
        with self.assertRaisesRegex(ValueError, "credentials"):
            bundle.export(self.store, [ref], self.archive)
        self.assertFalse(self.archive.exists())
        def change(payloads, manifest, records):
            row = next(item for item in records["versions"] if item["ref"] == self.ref)
            row["record"]["document"] = environment
            row["ref"] = "v-" + request_digest(row["record"])
            manifest["roots"] = [row["ref"]]
        self.assert_rejected(self.changed(change), "credentials")

    def test_revision_and_derivation_conflicts_leave_destination_unchanged(self):
        self.export()
        register_definition(self.target, document("EnvironmentInterface", {"operations": {}, "events": {"other": {"schema": True}}}),
                            artifact_id="interface")
        before = self.counts(self.target)
        with self.assertRaisesRegex(ValueError, "revision"):
            bundle.import_bundle(self.archive, self.target)
        self.assertEqual(self.counts(self.target), before)

    def test_existing_blob_conflict_rolls_back_without_overwriting_bytes(self):
        self.export()
        with zipfile.ZipFile(self.archive) as archive:
            records = json.loads(archive.read("records.json"))
        resource = next(row for row in records["resources"] if row["class"] == "File")
        with database(self.target) as db, transaction(db):
            db.execute("INSERT INTO blobs(id,bytes) VALUES(?,?)", (resource["ref"], b"conflicting bytes"))
        before = self.counts(self.target)
        with self.assertRaisesRegex(ValueError, "different bytes"):
            bundle.import_bundle(self.archive, self.target)
        self.assertEqual(self.counts(self.target), before)
        with database(self.target) as db:
            self.assertEqual(db.execute("SELECT bytes FROM blobs WHERE id=?", (resource["ref"],)).fetchone()[0], b"conflicting bytes")

    def test_legacy_artifact_conflict_keeps_legacy_data(self):
        self.export()
        with database(self.target) as db, transaction(db):
            legacy = persist_version(db, {"id": "interface", "name": "old", "kind": "environment", "dependencies": []})
        before = self.counts(self.target)
        with self.assertRaisesRegex(ValueError, "not a definition"):
            bundle.import_bundle(self.archive, self.target)
        self.assertEqual(self.counts(self.target), before)
        with database(self.target) as db:
            self.assertIsNotNone(db.execute("SELECT id FROM versions WHERE id=?", (legacy,)).fetchone())

    def test_conflicting_archive_revisions_are_rejected(self):
        def change(payloads, manifest, records):
            next(row for row in records["versions"] if row["ref"] == self.revision)["revision"] = 1
        self.assert_rejected(self.changed(change), "Conflicting.*revision")

    def test_exact_identity_with_different_derivation_is_rejected(self):
        self.export()
        bundle.import_bundle(self.archive, self.target)
        def change(payloads, manifest, records):
            records["derivations"][0]["summary"] = "Rewritten provenance"
        changed = self.changed(change)
        before = read_definition(self.target, self.revision)
        with self.assertRaisesRegex(ValueError, "provenance"):
            bundle.import_bundle(changed, self.target)
        self.assertEqual(read_definition(self.target, self.revision), before)

    def test_partial_database_failure_rolls_back_all_destination_content(self):
        self.export()
        before = self.counts(self.target)
        original = bundle._write_versions
        calls = 0
        def fail(db, records):
            nonlocal calls
            calls += 1
            original(db, records)
            if calls == 2:
                raise sqlite3.OperationalError("Injected destination failure")
        with patch.object(bundle, "_write_versions", side_effect=fail), self.assertRaisesRegex(ValueError, "Injected"):
            bundle.import_bundle(self.archive, self.target)
        self.assertEqual(self.counts(self.target), before)

    def test_missing_base_and_unreachable_versions_are_rejected(self):
        def missing(payloads, manifest, records):
            records["versions"] = [row for row in records["versions"] if row["ref"] != self.base]
        self.assert_rejected(self.changed(missing), "Unknown definition|FOREIGN KEY")
        self.assert_rejected(self.changed(lambda p, m, r: m.update(roots=[self.base])), "unreferenced")

    def test_duplicate_json_keys_and_nonfinite_numbers_are_rejected(self):
        self.export()
        with zipfile.ZipFile(self.archive) as source:
            payloads = {name: source.read(name) for name in source.namelist()}
        for index, raw in enumerate((b'{"format":"a","format":"b"}', b'{"format":1e999}')):
            path = self.root / f"invalid-json-{index}.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for name, data in payloads.items():
                    archive.writestr(name, raw if name == "manifest.json" else data)
            self.assert_rejected(path, "Duplicate|Nonfinite")
