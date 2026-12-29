"""Fixed-resource identities, capture integrity and isolated materializations."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from optpilot import definition_resources as resources
from optpilot._content_identity import canonical_json_bytes
from optpilot._experiment_store import database, transaction


HELLO_REF = "blob:sha256:cedaa3e5f3cf2cb5be409cadd7ed68b4cca58b5170bc218ba668ace4ce51bc74"
GOLDEN_DIRECTORY = "directory:sha256:54329a493b5d49f5c19867b5e7204060b2f6f7237bbe8f4d1d0778f79d012e9d"
EMPTY_DIRECTORY = "directory:sha256:81cd0adaa760436a4fd652fc6d545a28760ee8aab5edebefbde5cd67e40c1236"


class DefinitionResourceTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.source = self.root / "source"
        self.source.mkdir()
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for directory, subdirectories, filenames in os.walk(self.root, followlinks=False):
            for name in [directory, *(str(Path(directory) / child) for child in subdirectories + filenames)]:
                path = Path(name)
                if not path.is_symlink():
                    try:
                        path.chmod(0o755 if path.is_dir() else 0o644)
                    except FileNotFoundError:
                        pass

    def file_entry(self, name="file", *, executable=False):
        return {"path": name, "kind": "file", "blob": HELLO_REF, "executable": executable}

    def raw_manifest(self, manifest, *, raw=None):
        payload = canonical_json_bytes(manifest) if raw is None else raw
        # Deliberately bypass the resource writer to exercise untrusted storage.
        reference = "directory:sha256:" + hashlib.sha256(b"optpilot/directory/v1\0" + payload).hexdigest()
        with database(self.store) as db, transaction(db):
            db.execute("INSERT OR REPLACE INTO blobs(id,bytes) VALUES (?,?)", (HELLO_REF, b"hello\n"))
            db.execute("INSERT OR REPLACE INTO blobs(id,bytes) VALUES (?,?)", (reference, payload))
        return {"class": "Directory", "ref": reference}

    def freeze_simple(self):
        (self.source / "hello").write_bytes(b"hello\n")
        (self.source / "empty").mkdir()
        return resources.freeze_directory(self.store, self.source)

    def test_repeated_reads_reuse_only_manifest_validation(self):
        directory = self.freeze_simple()
        resources._check_manifest_bytes.cache_clear()
        self.addCleanup(resources._check_manifest_bytes.cache_clear)
        with patch.object(resources, "validate_directory_manifest", wraps=resources.validate_directory_manifest) as check:
            first = resources.read_directory(self.store, directory)
            first["entries"][0]["path"] = "mutated"
            second = resources.read_directory(self.store, directory)
            self.assertEqual(second["entries"][0]["path"], "empty")
            self.assertEqual(check.call_count, 1)

            other = self.root / "other"
            with database(other) as db, transaction(db):
                db.execute("INSERT INTO blobs(id,bytes) VALUES (?,?)", (directory["ref"], canonical_json_bytes(second)))
            with self.assertRaisesRegex(ValueError, "Unknown frozen resource"):
                resources.read_directory(other, directory)
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"damaged", HELLO_REF))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                resources.read_directory(self.store, directory)
            self.assertEqual(check.call_count, 1)

    def test_large_and_invalid_manifests_do_not_populate_cache(self):
        directory = self.freeze_simple()
        invalid = self.raw_manifest(None, raw=b'{"entries":[],"entries":[]}')
        resources._check_manifest_bytes.cache_clear()
        self.addCleanup(resources._check_manifest_bytes.cache_clear)
        with patch.object(resources, "_MAX_CACHED_MANIFEST_BYTES", 1):
            self.assertEqual(len(resources.read_directory(self.store, directory)["entries"]), 2)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "Duplicate JSON property"):
                resources.read_directory(self.store, invalid)
        self.assertEqual(resources._check_manifest_bytes.cache_info().currsize, 0)

    def test_file_and_directory_golden_hashes_preserve_existing_blob_domain(self):
        file = self.source / "run.sh"
        file.write_bytes(b"hello\n")
        file.chmod(0o751)
        (self.source / "empty").mkdir()
        self.assertEqual(resources.freeze_file(self.store, file), {"class": "File", "ref": HELLO_REF})
        if os.name == "nt":
            # Windows exposes the read-only attribute, not POSIX execute bits.
            # The immutable encoding still represents an executable entry.
            with database(self.store) as db, transaction(db):
                directory = resources.store_directory(db, {
                    "format": resources.DIRECTORY_FORMAT,
                    "entries": [{"path": "empty", "kind": "directory"}, self.file_entry("run.sh", executable=True)],
                })
        else:
            directory = resources.freeze_directory(self.store, self.source)
        self.assertEqual(directory, {"class": "Directory", "ref": GOLDEN_DIRECTORY})
        expected_bytes = (
            b'{"entries":[{"kind":"directory","path":"empty"},{"blob":"'
            + HELLO_REF.encode()
            + b'","executable":true,"kind":"file","path":"run.sh"}],"format":"optpilot.directory.v1"}'
        )
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT bytes FROM blobs WHERE id=?", (GOLDEN_DIRECTORY,)).fetchone()[0], expected_bytes)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 2)
        self.assertEqual(resources.read_file(self.store, {"class": "File", "ref": HELLO_REF}), b"hello\n")

    def test_empty_directory_and_explicit_parent_directories_are_preserved(self):
        empty = resources.freeze_directory(self.store, self.source)
        self.assertEqual(empty["ref"], EMPTY_DIRECTORY)
        (self.source / "nested" / "empty").mkdir(parents=True)
        frozen = resources.freeze_directory(self.store, self.source)
        self.assertEqual(resources.read_directory(self.store, frozen)["entries"], [
            {"path": "nested", "kind": "directory"}, {"path": "nested/empty", "kind": "directory"},
        ])
        target = resources.materialize_resource(self.store, frozen, self.root / "copy")
        self.assertTrue((target / "nested" / "empty").is_dir())

    def test_source_edits_and_writable_copies_do_not_change_frozen_content(self):
        frozen = self.freeze_simple()
        (self.source / "hello").write_bytes(b"edited source")
        writable = resources.materialize_resource(self.store, frozen, self.root / "writable", writable=True)
        (writable / "hello").write_bytes(b"edited copy")
        (writable / "new").write_text("private", encoding="utf-8")
        readonly = resources.materialize_resource(self.store, frozen, self.root / "readonly")
        self.assertEqual((readonly / "hello").read_bytes(), b"hello\n")
        self.assertEqual(resources.read_directory(self.store, frozen)["entries"], [
            {"path": "empty", "kind": "directory"}, self.file_entry("hello"),
        ])
        self.assertNotEqual((self.source / "hello").stat().st_ino, (readonly / "hello").stat().st_ino)
        self.assertNotEqual((writable / "hello").stat().st_ino, (readonly / "hello").stat().st_ino)

    @unittest.skipIf(os.name == "nt", "POSIX execute/mode bits")
    def test_readonly_and_writable_modes_preserve_only_execute_semantics(self):
        (self.source / "run").write_text("run", encoding="utf-8")
        (self.source / "run").chmod(0o711)
        (self.source / "data").write_text("data", encoding="utf-8")
        (self.source / "data").chmod(0o640)
        (self.source / "folder").mkdir()
        frozen = resources.freeze_directory(self.store, self.source)
        for writable in (False, True):
            target = resources.materialize_resource(self.store, frozen, self.root / str(writable), writable=writable)
            self.assertEqual(stat.S_IMODE((target / "run").stat().st_mode), 0o755 if writable else 0o555)
            self.assertEqual(stat.S_IMODE((target / "data").stat().st_mode), 0o644 if writable else 0o444)
            self.assertEqual(stat.S_IMODE((target / "folder").stat().st_mode), 0o755 if writable else 0o555)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755 if writable else 0o555)
        file_ref = resources.freeze_file(self.store, self.source / "run")
        target = resources.materialize_resource(self.store, file_ref, self.root / "file-copy")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o444)

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_materialized_windows_files_are_readonly_unless_requested_writable(self):
        directory = self.freeze_simple()
        standalone = resources.freeze_file(self.store, self.source / "hello")
        for writable in (False, True):
            target = resources.materialize_resource(
                self.store, directory, self.root / f"directory-{writable}", writable=writable
            )
            file_copy = resources.materialize_resource(
                self.store, standalone, self.root / f"file-{writable}", writable=writable
            )
            for path in (target / "hello", file_copy):
                with self.subTest(path=path):
                    self.assertEqual(path.read_bytes(), b"hello\n")
                    readonly = path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
                    self.assertEqual(bool(readonly), not writable)

    def test_directory_entries_are_sorted_by_exact_utf8_paths(self):
        names = ["é", "z", "A", "中"]
        for name in names:
            (self.source / name).write_text(name, encoding="utf-8")
        manifest = resources.read_directory(self.store, resources.freeze_directory(self.store, self.source))
        self.assertEqual([entry["path"] for entry in manifest["entries"]], sorted(names, key=lambda name: name.encode("utf-8")))

    def test_invalid_paths_and_malformed_manifests_are_rejected_on_read(self):
        bad_paths = ["", "/absolute", "../outside", "a/../b", "./file", "a//b", "a/", "a\\b", "a\0b"]
        for path in bad_paths:
            with self.subTest(path=path):
                reference = self.raw_manifest({"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry(path)]})
                with self.assertRaises(ValueError):
                    resources.read_directory(self.store, reference)
        for manifest in (
            {"format": "wrong", "entries": []},
            {"format": resources.DIRECTORY_FORMAT, "entries": [], "extra": True},
            {"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry("file"), self.file_entry("file")]},
            {"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry("b"), self.file_entry("a")]},
            {"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry("parent/file")]},
            {"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry("parent"), self.file_entry("parent/file")]},
            {"format": resources.DIRECTORY_FORMAT, "entries": [{**self.file_entry(), "executable": 1}]},
        ):
            with self.subTest(manifest=manifest):
                with self.assertRaises(ValueError):
                    resources.read_directory(self.store, self.raw_manifest(manifest))

    def test_manifest_bytes_must_be_canonical_and_duplicate_free(self):
        manifest = {"format": resources.DIRECTORY_FORMAT, "entries": []}
        for raw in (
            json.dumps(manifest, indent=2).encode(),
            b'{"entries":[],"entries":[],"format":"optpilot.directory.v1"}',
            b'{"entries":NaN,"format":"optpilot.directory.v1"}',
            b'\xff',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    resources.read_directory(self.store, self.raw_manifest(manifest, raw=raw))

    def test_directory_read_verifies_manifest_and_every_file_digest(self):
        frozen = self.freeze_simple()
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"tampered", HELLO_REF))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            resources.read_directory(self.store, frozen)
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            resources.materialize_resource(self.store, frozen, self.root / "absent")
        self.assertFalse((self.root / "absent").exists())
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"tampered", frozen["ref"]))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            resources.read_directory(self.store, frozen)

    def test_missing_blobs_and_resource_type_mismatches_are_rejected(self):
        frozen = self.freeze_simple()
        with database(self.store) as db, transaction(db):
            db.execute("DELETE FROM blobs WHERE id=?", (HELLO_REF,))
        with self.assertRaisesRegex(ValueError, "Unknown"):
            resources.read_directory(self.store, frozen)
        for resource in (
            {"class": "File", "ref": frozen["ref"]}, {"class": "Directory", "ref": HELLO_REF},
            {"class": "Directory", "ref": frozen["ref"], "path": "."},
            {"class": "Directory", "ref": None}, {"class": "Other", "ref": HELLO_REF},
        ):
            with self.subTest(resource=resource):
                with database(self.store) as db, self.assertRaises(ValueError):
                    resources.verify_resource(db, resource)

    def test_existing_blob_with_different_bytes_is_not_silently_ignored(self):
        file = self.source / "file"
        file.write_bytes(b"hello\n")
        with database(self.store) as db, transaction(db):
            db.execute("INSERT INTO blobs(id,bytes) VALUES (?,?)", (HELLO_REF, b"corruption"))
        with self.assertRaisesRegex(ValueError, "different bytes"):
            resources.freeze_file(self.store, file)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT bytes FROM blobs WHERE id=?", (HELLO_REF,)).fetchone()[0], b"corruption")

    def test_import_rolls_back_all_new_blobs_when_existing_content_is_corrupt(self):
        (self.source / "a-new").write_bytes(b"new")
        (self.source / "z-existing").write_bytes(b"hello\n")
        with database(self.store) as db, transaction(db):
            db.execute("INSERT INTO blobs(id,bytes) VALUES (?,?)", (HELLO_REF, b"corruption"))
        with self.assertRaises(ValueError):
            resources.freeze_directory(self.store, self.source)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 1)

    def test_no_existing_destination_is_overwritten_or_cleaned(self):
        frozen = self.freeze_simple()
        existing = self.root / "existing"
        existing.mkdir()
        (existing / "keep").write_bytes(b"untouched")
        with self.assertRaises(FileExistsError):
            resources.materialize_resource(self.store, frozen, existing)
        self.assertEqual((existing / "keep").read_bytes(), b"untouched")
        file_ref = {"class": "File", "ref": HELLO_REF}
        with self.assertRaises(FileExistsError):
            resources.materialize_resource(self.store, file_ref, existing / "keep")
        self.assertEqual((existing / "keep").read_bytes(), b"untouched")

    def test_partial_write_failure_removes_only_its_new_destination(self):
        frozen = self.freeze_simple()
        sibling = self.root / "keep"
        sibling.write_bytes(b"keep")
        target = self.root / "copy"
        with patch.object(resources.os, "write", side_effect=OSError("simulated disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertFalse(target.exists())
        self.assertEqual(sibling.read_bytes(), b"keep")
        self.assertEqual(resources.read_directory(self.store, frozen)["entries"][1]["blob"], HELLO_REF)

    def test_interruption_after_partial_creation_cleans_the_new_tree(self):
        frozen = self.freeze_simple()
        original = resources._write_new_file
        target = self.root / "interrupted"
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt("simulated interruption")
        with patch.object(resources, "_write_new_file", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                resources.materialize_resource(self.store, frozen, target)
        self.assertFalse(target.exists())

    def test_failure_cleanup_preserves_unrelated_files_added_to_destination(self):
        frozen = self.freeze_simple()
        original = resources._write_new_file
        target = self.root / "shared-during-failure"
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            (target / "not-owned").write_bytes(b"keep")
            raise OSError("simulated failure")
        with patch.object(resources, "_write_new_file", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "simulated failure"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertEqual((target / "not-owned").read_bytes(), b"keep")
        self.assertFalse((target / "hello").exists())
        self.assertFalse((target / "empty").exists())

    def test_final_permission_failure_cleans_already_readonly_directories(self):
        frozen = self.freeze_simple()
        original = resources._chmod_owned
        target = self.root / "permission-failure"
        def fail_last(path, identity, mode, *, owned=None):
            if path == target and mode == 0o555:
                raise OSError("simulated permission failure")
            return original(path, identity, mode, owned=owned)
        with patch.object(resources, "_chmod_owned", side_effect=fail_last):
            with self.assertRaisesRegex(OSError, "permission failure"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertFalse(target.exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink support required")
    def test_changed_owned_parent_is_not_followed_or_cleaned(self):
        (self.source / "nested").mkdir()
        (self.source / "nested" / "file").write_bytes(b"hello\n")
        frozen = resources.freeze_directory(self.store, self.source)
        target = self.root / "copy"
        outside = self.root / "outside"
        outside.mkdir()
        original = resources._make_directory
        moved = self.root / "moved-owned-directory"
        def replace_parent(path, owned):
            original(path, owned)
            if path == target / "nested":
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
                path.rename(moved)
                try:
                    path.symlink_to(outside, target_is_directory=True)
                except OSError as error:
                    self.skipTest(str(error))
        with patch.object(resources, "_make_directory", side_effect=replace_parent):
            with self.assertRaisesRegex(ValueError, "changed"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertEqual(list(outside.iterdir()), [])
        # The replacement belongs to somebody else; failed cleanup preserves it.
        self.assertTrue((target / "nested").is_symlink())
        self.assertTrue(moved.is_dir())

    @unittest.skipUnless(resources._DESCRIPTOR_MUTATIONS, "descriptor-relative mutation support required")
    def test_parent_swap_inside_file_open_cannot_create_an_outside_file(self):
        (self.source / "nested").mkdir()
        (self.source / "nested" / "file").write_bytes(b"hello\n")
        frozen = resources.freeze_directory(self.store, self.source)
        target, outside, moved = self.root / "copy", self.root / "outside", self.root / "moved"
        outside.mkdir()
        original = os.open
        swapped = False
        def replace(path, flags, *args, **kwargs):
            nonlocal swapped
            if Path(path).name == "file" and flags & os.O_CREAT and not swapped:
                swapped = True
                (target / "nested").rename(moved)
                (target / "nested").symlink_to(outside, target_is_directory=True)
            return original(path, flags, *args, **kwargs)
        with patch.object(resources.os, "open", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "changed"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertTrue(swapped)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list(moved.iterdir()), [])
        self.assertTrue((target / "nested").is_symlink())

    @unittest.skipUnless(resources._DESCRIPTOR_MUTATIONS, "descriptor-relative mutation support required")
    def test_parent_swap_inside_mkdir_cannot_create_an_outside_directory(self):
        (self.source / "nested" / "child").mkdir(parents=True)
        frozen = resources.freeze_directory(self.store, self.source)
        target, outside, moved = self.root / "copy", self.root / "outside", self.root / "moved"
        outside.mkdir()
        original = os.mkdir
        swapped = False
        def replace(path, *args, **kwargs):
            nonlocal swapped
            if Path(path).name == "child" and not swapped:
                swapped = True
                (target / "nested").rename(moved)
                (target / "nested").symlink_to(outside, target_is_directory=True)
            return original(path, *args, **kwargs)
        with patch.object(resources.os, "mkdir", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "changed"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertTrue(swapped)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list(moved.iterdir()), [])

    @unittest.skipUnless(resources._DESCRIPTOR_MUTATIONS, "descriptor-relative mutation support required")
    def test_parent_swap_inside_cleanup_unlink_cannot_remove_an_outside_file(self):
        (self.source / "nested").mkdir()
        (self.source / "nested" / "file").write_bytes(b"hello\n")
        frozen = resources.freeze_directory(self.store, self.source)
        target, outside, moved = self.root / "copy", self.root / "outside", self.root / "moved"
        outside.mkdir()
        (outside / "file").write_bytes(b"keep outside")
        original_write = resources._write_new_file
        original_unlink = os.unlink
        swapped = False
        def fail_after_write(*args, **kwargs):
            original_write(*args, **kwargs)
            raise OSError("simulated failure after write")
        def replace(path, *args, **kwargs):
            nonlocal swapped
            if Path(path).name == "file" and not swapped:
                swapped = True
                (target / "nested").rename(moved)
                (target / "nested").symlink_to(outside, target_is_directory=True)
            return original_unlink(path, *args, **kwargs)
        with patch.object(resources, "_write_new_file", side_effect=fail_after_write), patch.object(
            resources.os, "unlink", side_effect=replace
        ):
            with self.assertRaisesRegex(OSError, "failure after write"):
                resources.materialize_resource(self.store, frozen, target)
        self.assertTrue(swapped)
        self.assertEqual((outside / "file").read_bytes(), b"keep outside")
        self.assertEqual(list(moved.iterdir()), [])

    def test_permission_fallback_does_not_use_unsupported_follow_symlinks_flag(self):
        target = self.root / "file"
        target.write_bytes(b"content")
        identity = resources._identity(target.stat())
        calls = []
        actual = os.chmod
        def chmod(path, mode, **kwargs):
            self.assertNotIn("follow_symlinks", kwargs)
            calls.append(mode)
            return actual(path, mode)
        with patch.object(resources.os, "O_NOFOLLOW", 0, create=True), patch.object(resources.os, "chmod", side_effect=chmod):
            resources._chmod_owned(target, identity, 0o444)
        self.assertEqual(calls, [0o444])

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink support required")
    def test_source_root_and_descendant_symlinks_are_rejected(self):
        outside = self.root / "outside"
        outside.write_bytes(b"outside")
        link = self.source / "link"
        try:
            link.symlink_to(outside)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaises(ValueError):
            resources.freeze_file(self.store, link)
        with self.assertRaises(ValueError):
            resources.freeze_directory(self.store, self.source)
        root_link = self.root / "linked-root"
        root_link.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(ValueError):
            resources.freeze_directory(self.store, root_link)
        link.unlink()
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            resources.freeze_directory(self.store, self.source)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO support required")
    def test_special_files_are_rejected_without_opening_or_hanging(self):
        fifo = self.source / "pipe"
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            resources.freeze_file(self.store, fifo)
        with self.assertRaises(ValueError):
            resources.freeze_directory(self.store, self.source)

    def test_windows_cross_accessor_snapshot_preserves_stable_fields(self):
        common = dict(st_dev=2, st_ino=3, st_size=4, st_mode=stat.S_IFREG | 0o644,
                      st_mtime_ns=10, st_birthtime_ns=11)
        path = SimpleNamespace(**common, st_ctime_ns=11)
        descriptor = SimpleNamespace(**common, st_ctime_ns=12)
        with patch.object(resources.os, "name", "nt"):
            self.assertTrue(resources._same_open_file(path, descriptor))
            for field, value in common.items():
                with self.subTest(field=field):
                    changed = SimpleNamespace(**{**common, field: value + 1}, st_ctime_ns=12)
                    self.assertFalse(resources._same_open_file(path, changed))
            del descriptor.st_birthtime_ns
            self.assertFalse(resources._same_open_file(path, descriptor))
            del path.st_birthtime_ns
            self.assertFalse(resources._same_open_file(path, descriptor))
            descriptor.st_ctime_ns = path.st_ctime_ns
            self.assertTrue(resources._same_open_file(path, descriptor))

    @unittest.skipUnless(os.name == "nt", "Windows file timestamps")
    def test_windows_file_with_distinct_creation_and_modification_timestamps(self):
        path = self.source / "fixture.py"
        path.write_bytes(b"pass\n")
        os.utime(path, (1700000000, 1700000000))
        ref = resources.freeze_directory(self.store, self.source)
        self.assertEqual(ref, resources.freeze_directory(self.store, self.source))
        self.assertEqual(resources.read_file(self.store, resources.freeze_file(self.store, path)), b"pass\n")

    def test_file_metadata_change_during_capture_is_rejected(self):
        path = self.source / "file"
        path.write_bytes(b"original")
        file_stat = os.fstat
        calls = 0

        def metadata_changed(descriptor):
            nonlocal calls
            info = file_stat(descriptor)
            calls += 1
            if calls == 1:
                return info
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode,
                                   st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                   st_ctime_ns=info.st_ctime_ns + 1)

        with patch.object(resources.os, "fstat", side_effect=metadata_changed):
            with self.assertRaisesRegex(ValueError, "changed during capture"):
                resources.freeze_file(self.store, path)
        self.assertEqual(calls, 2)
        self.assertFalse(self.store.exists())

    def test_file_changes_during_capture_are_rejected(self):
        source = self.source / "file"
        source.write_bytes(b"original")
        original = resources._read_file_descriptor
        def changed(descriptor):
            result = original(descriptor)
            source.write_bytes(b"changed")
            return result
        with patch.object(resources, "_read_file_descriptor", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed"):
                resources.freeze_file(self.store, source)
        self.assertFalse(self.store.exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink support required")
    def test_source_replaced_by_symlink_before_open_is_never_read(self):
        source = self.source / "file"
        source.write_bytes(b"original")
        outside = self.root / "outside"
        outside.write_bytes(b"private outside content")
        original = os.open
        def replace(path, flags, *args, **kwargs):
            source.rename(self.source / "original")
            try:
                source.symlink_to(outside)
            except OSError as error:
                self.skipTest(str(error))
            return original(path, flags, *args, **kwargs)
        with patch.object(resources.os, "open", side_effect=replace), patch.object(
            resources, "_read_file_descriptor", side_effect=AssertionError("outside source was read")
        ):
            with self.assertRaises(ValueError):
                resources.freeze_file(self.store, source)
        self.assertFalse(self.store.exists())

    def test_early_file_changes_while_capturing_later_files_are_rejected(self):
        first = self.source / "a"
        first.write_bytes(b"first")
        (self.source / "z").write_bytes(b"last")
        original = resources._read_file_descriptor
        calls = 0
        def changed(descriptor):
            nonlocal calls
            result = original(descriptor)
            calls += 1
            if calls == 2:
                first.write_bytes(b"changed")
            return result
        with patch.object(resources, "_read_file_descriptor", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed"):
                resources.freeze_directory(self.store, self.source)
        self.assertFalse(self.store.exists())

    def test_case_and_unicode_alias_collisions_follow_target_filesystem(self):
        for names in (("Alpha", "alpha"), ("é", "e\u0301")):
            with self.subTest(names=names):
                probe = self.root / "probe"
                probe.mkdir()
                (probe / names[0]).write_bytes(b"probe")
                aliased = (probe / names[1]).exists()
                (probe / names[0]).unlink()
                probe.rmdir()
                entries = sorted([self.file_entry(name) for name in names], key=lambda entry: entry["path"].encode("utf-8"))
                frozen = self.raw_manifest({"format": resources.DIRECTORY_FORMAT, "entries": entries})
                # The immutable tree is valid even if this filesystem cannot represent it.
                self.assertEqual(resources.read_directory(self.store, frozen)["entries"], entries)
                target = self.root / ("case" if names[0] == "Alpha" else "unicode")
                if aliased:
                    with self.assertRaises(FileExistsError):
                        resources.materialize_resource(self.store, frozen, target)
                    self.assertFalse(target.exists())
                else:
                    resources.materialize_resource(self.store, frozen, target)
                    self.assertEqual(len(list(target.iterdir())), 2)

    def test_windows_incompatible_names_are_only_a_target_platform_constraint(self):
        for name in ("CON", "bad:name", "trailing.", "trail "):
            with self.subTest(name=name):
                frozen = self.raw_manifest({"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry(name)]})
                self.assertEqual(resources.read_directory(self.store, frozen)["entries"][0]["path"], name)
                target = self.root / ("target" + str(len(name)) + name[0])
                if os.name == "nt":
                    with self.assertRaises(ValueError):
                        resources.materialize_resource(self.store, frozen, target)
                    self.assertFalse(target.exists())
                else:
                    resources.materialize_resource(self.store, frozen, target)
                    self.assertEqual((target / name).read_bytes(), b"hello\n")

    def test_helpers_work_in_existing_transaction_without_new_tables(self):
        with database(self.store) as db, transaction(db):
            before = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            file = resources.store_file(db, b"hello\n")
            manifest = {"format": resources.DIRECTORY_FORMAT, "entries": [self.file_entry()]}
            directory = resources.store_directory(db, manifest)
            self.assertEqual(resources.verify_resource(db, file), b"hello\n")
            self.assertEqual(resources.verify_resource(db, directory), manifest)
            after = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertEqual(before, after)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
