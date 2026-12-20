"""Backend source capture preserves the old copy's exact resource identity."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import _backend_source
from optpilot._backend_source import freeze_backend_source
from optpilot._experiment_store import database, transaction
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory, read_directory, read_file
from optpilot.docker_execution_backend import DockerExecutionBackend


IMAGE = "sha256:" + "1" * 64


def legacy_copy_binding_source(store, root, *, include_file_symlinks):
    """Retain both former binding implementations as an independent reference."""
    with tempfile.TemporaryDirectory() as temporary:
        staging = Path(temporary)
        for path in root.rglob("*"):
            if (path.is_file() and (include_file_symlinks or not path.is_symlink())
                    and path.suffix in (".py", ".json", ".sql") and "__pycache__" not in path.parts):
                target = staging / "optpilot" / path.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
                if include_file_symlinks:
                    target.chmod(0o644)
        return freeze_directory(store, staging)


class BackendSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.store = self.root / "store"

    def write(self, name, data=b"print('original')\n"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def capture(self, *, include_file_symlinks=True, store=None):
        return freeze_backend_source(store or self.store, self.source,
                                     include_file_symlinks=include_file_symlinks)

    def assert_reference(self, include_file_symlinks=True):
        actual = self.capture(include_file_symlinks=include_file_symlinks)
        expected = legacy_copy_binding_source(self.root / "reference", self.source,
                                             include_file_symlinks=include_file_symlinks)
        self.assertEqual(actual, expected)
        self.assertEqual(read_directory(self.store, actual), read_directory(self.root / "reference", expected))
        return actual

    def test_matches_legacy_bytes_modes_parents_and_selected_file_types(self):
        self.write("main.py").chmod(0o755)
        self.write("schemas/中文.json", b'{"value":false}\n')
        self.write("migrations/nested/001.sql", b"SELECT 1;\n")
        self.write("same.py")
        self.write("ignored.txt")
        self.write("__pycache__/ignored.py")
        (self.source / "empty").mkdir()
        for include in (True, False):
            with self.subTest(include_file_symlinks=include):
                reference = self.assert_reference(include)
                entries = read_directory(self.store, reference)["entries"]
                self.assertEqual([entry["path"] for entry in entries], [
                    "optpilot", "optpilot/main.py", "optpilot/migrations", "optpilot/migrations/nested",
                    "optpilot/migrations/nested/001.sql", "optpilot/same.py", "optpilot/schemas",
                    "optpilot/schemas/中文.json",
                ])
                self.assertTrue(all(entry.get("executable") is False for entry in entries if entry["kind"] == "file"))

    def test_empty_selection_matches_legacy_without_synthetic_package_directory(self):
        self.write("README.md")
        for include in (True, False):
            self.assertEqual(read_directory(self.store, self.assert_reference(include))["entries"], [])

    def test_each_capture_observes_changes_and_populates_an_independent_store(self):
        path = self.write("main.py")
        original = self.assert_reference()
        other_store = self.root / "other-store"
        self.assertEqual(self.capture(store=other_store), original)
        self.assertEqual(read_directory(other_store, original), read_directory(self.store, original))
        path.write_bytes(b"print('modified')\n")
        modified = self.assert_reference()
        self.assertNotEqual(modified, original)
        added = self.write("new/module.py")
        with_added = self.assert_reference()
        self.assertNotEqual(with_added, modified)
        added.unlink()
        self.assertEqual(self.assert_reference(), modified)
        path.write_bytes(b"print('original')\n")
        self.assertEqual(self.assert_reference(), original)
        original_file = next(entry for entry in read_directory(other_store, original)["entries"]
                             if entry["kind"] == "file")
        self.assertEqual(read_file(other_store, {"class": "File", "ref": original_file["blob"]}),
                         b"print('original')\n")

    @unittest.skipUnless(os.name == "posix", "Source link compatibility requires POSIX links")
    def test_preserves_distinct_file_link_policies_and_omits_directory_links(self):
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "target.py"
        target.write_bytes(b"linked bytes\n")
        (self.source / "linked.py").symlink_to(target)
        (self.source / "linked-directory").symlink_to(outside, target_is_directory=True)
        (self.source / "broken.py").symlink_to(outside / "missing.py")
        function_ref = self.assert_reference(True)
        candidate_ref = self.assert_reference(False)
        self.assertNotEqual(function_ref, candidate_ref)
        entries = read_directory(self.store, function_ref)["entries"]
        self.assertEqual([entry["path"] for entry in entries], ["optpilot", "optpilot/linked.py"])
        self.assertEqual(read_directory(self.store, candidate_ref)["entries"], [])
        target.write_bytes(b"changed linked bytes\n")
        self.assertNotEqual(self.assert_reference(True), function_ref)
        self.assertEqual(self.assert_reference(False), candidate_ref)

    def test_source_mutation_during_capture_is_rejected_before_writing(self):
        path = self.write("main.py")
        capture_file = _backend_source._capture_file

        def mutate(source, before):
            value = capture_file(source, before)
            path.write_bytes(b"concurrent mutation\n")
            return value

        with patch.object(_backend_source, "_capture_file", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "source changed during capture"):
                self.capture()
        self.assertFalse((self.store / "experiments.sqlite3").exists())

    def test_existing_store_corruption_is_not_hidden_by_previous_capture(self):
        self.write("main.py")
        reference = self.capture()
        file = next(entry for entry in read_directory(self.store, reference)["entries"] if entry["kind"] == "file")
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corrupt bytes", file["blob"]))
        with self.assertRaisesRegex(ValueError, "different bytes"):
            self.capture()

    @unittest.skipUnless(os.name == "posix", "Docker backend construction requires POSIX")
    def test_both_backend_bindings_use_the_same_reference_and_unchanged_deployment(self):
        self.write("main.py")
        backends = [
            (DockerExecutionBackend(self.root / "functions", resource_store=self.store, image_id=IMAGE),
             "optpilot.docker_execution_backend", True),
            (CandidateDockerBackend(self.root / "candidate", resource_store=self.store, image_id=IMAGE),
             "optpilot.candidate_runtime", False),
        ]
        for backend, module, include in backends:
            with self.subTest(module=module), patch(module + ".__file__", str(self.source / "backend.py")):
                binding = backend.binding(self.store)
                self.assertEqual(binding["adapter"]["source"], self.assert_reference(include))
                self.assertEqual(binding["adapter"]["command"][1:], ["-m", module])
                self.assertEqual(binding["adapter"]["options_schema"], {"type": "null"})
                self.assertEqual(binding["config"], backend.config)
                self.assertEqual(binding["credentials"], {})


if __name__ == "__main__":
    unittest.main()
