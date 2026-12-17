"""Atomic source revisions of immutable definition snapshots."""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest

from optpilot._definition_semantics import iter_resource_references
from optpilot._experiment_store import database, transaction
from optpilot.definition_resources import freeze_directory, freeze_file, read_directory, read_file
from optpilot.definition_store import (
    DefinitionFileRevisionError,
    read_definition,
    register_definition,
    save_definition_file_revision,
)
from optpilot.definition_validation import DEFINITION_SCHEMA


class DefinitionFileRevisionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = root / "store"
        source = root / "source"
        (source / "sub" / "empty").mkdir(parents=True)
        (source / "main.py").write_bytes(b"raise AssertionError('never execute')\n")
        (source / "main.py").chmod(0o755)
        (source / "sub" / "copy.py").write_bytes((source / "main.py").read_bytes())
        (source / "sub" / "helper.py").write_bytes(b"helper")
        (source / "binary").write_bytes(b"\x00")
        (source / "control").write_bytes(b"text\x7f")
        (source / "encoded").write_bytes(b"\xff")
        (source / "large").write_bytes(b"0" * 262145)
        self.directory = freeze_directory(self.store, source)
        self.file = freeze_file(self.store, source / "main.py")
        self.entries = self.manifest(self.directory)
        interface = register_definition(self.store, {
            "$schema": DEFINITION_SCHEMA, "kind": "EnvironmentInterface",
            "spec": {"operations": {}, "events": {}},
        }, artifact_id="interface")
        self.document = {
            "$schema": DEFINITION_SCHEMA, "kind": "Environment",
            "spec": {
                "environment_interface": interface["ref"], "mode": "create", "backends": {},
                "implementation": {
                    "source": self.directory, "command": ["python", "main.py"],
                    "options_schema": {"examples": [self.directory]},
                },
                "config": {"source": self.directory, "data": [self.file, self.file], "label": self.file["ref"]},
            },
        }
        self.base = register_definition(self.store, self.document, artifact_id="plant", name="工厂")

    def manifest(self, resource):
        return {entry["path"]: entry for entry in read_directory(self.store, resource)["entries"]}

    def edit(self, path="main.py", text="print('新')\r\n"):
        return {"resource": self.directory["ref"] if path else self.file["ref"], "path": path,
                "expectedBlob": self.entries[path]["blob"] if path else self.file["ref"], "text": text}

    def save(self, edits, *, summary="更新程序", base=None):
        return save_definition_file_revision(self.store, base_ref=base or self.base["ref"], summary=summary, edits=edits)

    def counts(self):
        with database(self.store) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("blobs", "versions", "version_edges", "version_derivations"))

    def reject(self, code, edits, **kwargs):
        before = self.counts()
        with self.assertRaises(DefinitionFileRevisionError) as result:
            self.save(edits, **kwargs)
        self.assertEqual(result.exception.code, code)
        self.assertEqual(self.counts(), before)

    def test_multi_file_revision_preserves_snapshot_identity_paths_and_executable(self):
        edits = [self.edit(), self.edit("sub/helper.py", ""), self.edit("", "standalone")]
        before = copy.deepcopy(edits)
        saved = self.save(edits)
        self.assertEqual(edits, before)
        self.assertNotEqual(saved["ref"], self.base["ref"])
        self.assertEqual(saved, {**self.base, "ref": saved["ref"], "revision": 2})
        revised = read_definition(self.store, saved["ref"])
        self.assertEqual(revised["derivation"]["base"], self.base["ref"])
        self.assertEqual(revised["derivation"]["summary"], "更新程序")
        spec = revised["document"]["spec"]
        updated = spec["implementation"]["source"]
        self.assertEqual(spec["config"]["source"], updated)
        self.assertEqual(spec["implementation"]["options_schema"]["examples"], [self.directory])
        self.assertEqual(spec["config"]["label"], self.file["ref"])
        self.assertEqual(spec["config"]["data"][0], spec["config"]["data"][1])
        self.assertEqual(read_file(self.store, spec["config"]["data"][0]), b"standalone")
        entries = self.manifest(updated)
        self.assertEqual(set(entries), set(self.entries))
        for path, entry in self.entries.items():
            if path in ("main.py", "sub/helper.py"):
                self.assertEqual(entries[path], {**entry, "blob": entries[path]["blob"]})
                blob = {"class": "File", "ref": entries[path]["blob"]}
                self.assertEqual(read_file(self.store, blob), edits[0 if path == "main.py" else 1]["text"].encode())
            else:
                self.assertEqual(entries[path], entry)
        self.assertEqual(read_definition(self.store, self.base["ref"])["document"], self.document)
        self.assertEqual(self.manifest(self.directory), self.entries)
        counts = self.counts()
        self.assertEqual(self.save(list(reversed(edits))), saved)
        self.assertEqual(self.counts(), counts)
        self.reject("conflict", edits, summary="another summary")
        self.assertEqual(read_definition(self.store, saved["ref"]), revised)

    def test_concurrent_identical_saves_and_retry_after_another_branch(self):
        edits = [self.edit()]
        gate = threading.Barrier(2)

        def submit(_):
            gate.wait(timeout=10)
            return self.save(edits)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(submit, range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["revision"], 2)
        branch = self.save([self.edit(text="another")])
        self.assertEqual(branch["revision"], 3)
        self.assertEqual(self.save(edits), first)
        self.assertEqual(read_definition(self.store, branch["ref"])["derivation"]["base"], self.base["ref"])

    def test_indirect_dependency_is_neither_an_edit_target_nor_automatically_rebound(self):
        fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1" / "material"

        def load(name):
            return json.loads((fixtures / f"material-{name}-v1.json").read_text(encoding="utf-8"))

        interface = register_definition(self.store, load("interface"), artifact_id="material-interface")
        task = load("task")
        task["spec"]["environment_interface"] = interface["ref"]
        for _, resource in iter_resource_references(task):
            resource["ref"] = self.directory["ref"]
        base = register_definition(self.store, task, artifact_id="task")
        instance = load("instance")
        instance["spec"]["task"] = base["ref"]
        dependent = register_definition(self.store, instance, artifact_id="instance")
        self.reject("stale", [self.edit()], base=dependent["ref"])
        revised = self.save([self.edit()], base=base["ref"])
        self.assertNotEqual(revised["ref"], base["ref"])
        self.assertEqual(read_definition(self.store, dependent["ref"])["document"], instance)

    def test_old_or_nested_resource_is_not_editable(self):
        updated = self.save([self.edit()])
        self.reject("stale", [self.edit()], base=updated["ref"])
        child = self.edit("sub/helper.py")
        self.reject("stale", [{**child, "resource": child["expectedBlob"], "path": ""}])
        self.reject("stale", [self.edit()], base=self.base["dependencies"][0])
        self.reject("stale", [self.edit()], base="v-" + "0" * 64)
        self.reject("invalid", [self.edit()], base="latest")

    def test_invalid_requests_and_paths(self):
        edit = self.edit()
        for edits in ([], None, [edit, edit], [{**edit, "extra": True}], [{"resource": "file"}],
                      [{**edit, "text": 1}], [{**edit, "path": ""}], [{**self.edit(""), "path": "main.py"}],
                      [{**edit, "resource": "latest"}], [{**edit, "expectedBlob": "bad"}]):
            with self.subTest(edits=edits):
                self.reject("invalid", edits)
        for path in ("../main.py", "./main.py", "/main.py", "sub//helper.py", "sub\\helper.py", "a\x00b"):
            self.reject("invalid", [{**edit, "path": path}])
        for path in ("sub", "unknown.py"):
            self.reject("stale", [{**edit, "path": path}])
        for summary in ("", "  \n", 123, "a" * 4001):
            self.reject("invalid", [edit], summary=summary)
        self.reject("unchanged", [self.edit("sub/helper.py", "helper")])

    def test_text_bytes_and_batch_limits(self):
        for path in ("binary", "encoded", "control"):
            self.reject("binary", [self.edit(path)])
        for char in ("\x00", "\x0c", "\x1f", "\x7f"):
            self.reject("binary", [self.edit(text=char)])
        self.reject("invalid", [self.edit(text="\ud800")])
        self.reject("too_large", [self.edit("large")])
        self.reject("too_large", [self.edit(text="中" * 87382)])
        self.reject("too_large", [self.edit()] * 33)
        limit = "é" * 131072
        edits = [self.edit(path, limit) for path in ("", "main.py", "sub/copy.py", "sub/helper.py")]
        self.reject("too_large", [*edits, self.edit("binary")])
        self.assertEqual(self.save(edits, summary="字" * 4000)["revision"], 2)

    def test_rollback_after_new_blobs_and_manifest_have_been_written(self):
        stale = {**self.edit(""), "expectedBlob": self.entries["sub/helper.py"]["blob"]}
        self.reject("stale", [self.edit(), stale])
        self.reject("binary", [self.edit(), self.edit("binary")])
        self.assertEqual(self.save([self.edit()])["revision"], 2)

    def test_reject_tampered_base_even_when_replacing_the_damaged_blob(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corruption", self.file["ref"]))
        self.reject("stale", [self.edit(), self.edit("")])
