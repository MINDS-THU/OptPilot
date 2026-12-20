"""Fixed definition identities and coexistence with the existing ledger."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from optpilot import experiment
from optpilot._experiment_store import DEFINITION_RECORD_FORMAT, database, encode, persist_version, transaction
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.definition_store import (
    definition_dependency_inventory, definition_graph_page, definition_page, read_definition, register_definition, validate_saved_definition,
)
from optpilot.definition_validation import DEFINITION_SCHEMA


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/definition-v1/material"


def interface():
    return {"$schema": DEFINITION_SCHEMA, "kind": "EnvironmentInterface", "spec": {"operations": {}, "events": {}}}


class DefinitionStoreTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"

    def save_interface(self, **kwargs):
        return register_definition(self.store, interface(), artifact_id="empty-interface", **kwargs)

    def test_golden_identity_round_trip_and_identical_save(self):
        document = interface()
        saved = register_definition(self.store, document, artifact_id="empty-interface", name="Empty interface")
        self.assertEqual(saved["ref"], "v-ac5779c7f679ba96367039b72457d717e640dcfb3fba8adbf6b72105aaa2cd46")
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved, self.save_interface(name="Empty interface"))
        document["spec"]["events"]["unsaved"] = {"schema": True}
        self.assertEqual(read_definition(self.store, saved["ref"])["document"], interface())

    def test_revision_and_derivation_do_not_mutate_base(self):
        base = self.save_interface()
        changed = interface()
        changed["spec"]["events"]["ready"] = {"schema": {"type": "null"}}
        revised = register_definition(self.store, changed, artifact_id="empty-interface",
                                      base_version=base["ref"], summary="Add readiness event")
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(read_definition(self.store, base["ref"])["document"], interface())
        self.assertEqual(read_definition(self.store, revised["ref"])["derivation"]["base"], base["ref"])
        with self.assertRaisesRegex(ValueError, "different recorded derivation"):
            register_definition(self.store, changed, artifact_id="empty-interface",
                                base_version=base["ref"], summary="Rewrite history")
        self.assertEqual(read_definition(self.store, revised["ref"])["derivation"]["summary"], "Add readiness event")

    def test_unknown_refs_and_wrong_kinds_are_rejected_atomically(self):
        saved = self.save_interface()
        suite = {"$schema": DEFINITION_SCHEMA, "kind": "TaskSuite", "spec": {"name": "bad", "instances": [saved["ref"]]}}
        with self.assertRaisesRegex(ValueError, "TaskInstance"):
            register_definition(self.store, suite, artifact_id="bad-suite")
        suite["spec"]["instances"] = ["latest"]
        result = validate_saved_definition(self.store, suite)
        self.assertFalse(result.valid)
        self.assertIn("fixed definition version", str(result.to_dict()))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 1)

    def test_returning_to_old_content_does_not_rewrite_provenance_or_create_cycle(self):
        base = self.save_interface()
        changed = interface()
        changed["spec"]["events"]["ready"] = {"schema": True}
        second = register_definition(self.store, changed, artifact_id="empty-interface", base_version=base["ref"])
        with self.assertRaisesRegex(ValueError, "existing version cannot acquire"):
            self.save_interface(base_version=second["ref"])
        self.assertNotIn("derivation", read_definition(self.store, base["ref"]))
        self.assertEqual(read_definition(self.store, second["ref"])["derivation"]["base"], base["ref"])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM version_derivations").fetchone()[0], 1)

    def test_runtime_settings_is_not_a_ninth_saved_kind(self):
        runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": {"backends": {}, "participants": {}}}
        with self.assertRaisesRegex(ValueError, "launch configuration"):
            register_definition(self.store, runtime, artifact_id="runtime")

    def test_content_tampering_and_expected_kind(self):
        saved = self.save_interface()
        with self.assertRaisesRegex(ValueError, "Expected Task, found EnvironmentInterface"):
            read_definition(self.store, saved["ref"], expected_kind="Task")
        with database(self.store) as db, transaction(db):
            row = db.execute("SELECT spec FROM versions WHERE id=?", (saved["ref"],)).fetchone()
            record = json.loads(row[0])
            record["document"]["spec"]["events"]["forged"] = {"schema": True}
            db.execute("UPDATE versions SET spec=? WHERE id=?", (encode(record), saved["ref"]))
        with self.assertRaisesRegex(ValueError, "integrity"):
            read_definition(self.store, saved["ref"])

    def test_legacy_hash_bytes_queries_and_reads_stay_separate(self):
        legacy = {"id": "old-environment", "name": "Old environment", "kind": "environment",
                  "dependencies": [], "fileRefs": {}, "settings": {"size": 7}}
        with database(self.store) as db, transaction(db):
            old = persist_version(db, legacy)
            before = tuple(db.execute("SELECT * FROM versions WHERE id=?", (old,)).fetchone())
        new = self.save_interface()
        self.assertEqual(experiment.version(self.store, old)["definition"]["settings"], {"size": 7})
        self.assertEqual([v["id"] for v in experiment.graph(self.store)["versions"]], [old])
        self.assertEqual([v["id"] for v in experiment.version_page(self.store)["versions"]], [old])
        self.assertEqual([v["id"] for v in experiment.graph_page(self.store)["versions"]], [old])
        with self.assertRaisesRegex(ValueError, "definition API"):
            experiment.version(self.store, new["ref"])
        with self.assertRaisesRegex(ValueError, "definition API"):
            experiment.checkout(self.store, new["ref"], self.root / "draft")
        with self.assertRaisesRegex(ValueError, "not a definition-v1"):
            read_definition(self.store, old)
        with database(self.store) as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM versions WHERE id=?", (old,)).fetchone()), before)

    def test_definition_cursor_excludes_legacy_and_preserves_version_membership_and_derivation(self):
        base = self.save_interface()
        changed = interface()
        changed["spec"]["events"]["ready"] = {"schema": True}
        revision = register_definition(self.store, changed, artifact_id="empty-interface", base_version=base["ref"])
        with database(self.store) as db, transaction(db):
            persist_version(db, {"id": "old", "name": "Old", "kind": "environment", "dependencies": []})
        first = definition_page(self.store, limit=1)
        self.assertEqual(first["definitions"], [{"ref": revision["ref"], "artifact_id": "empty-interface",
            "name": "empty-interface", "kind": "EnvironmentInterface", "revision": 2, "base_ref": base["ref"]}])
        cursor = first["next_cursor"]
        self.assertTrue(first["has_more"])
        third = self.save_interface(name="Another version")
        rest = definition_page(self.store, limit=1, cursor=cursor)
        self.assertEqual([item["ref"] for item in rest["definitions"]], [base["ref"]])
        self.assertIsNone(rest["next_cursor"])
        self.assertEqual(definition_page(self.store, kind="EnvironmentInterface")["definitions"][0]["ref"], third["ref"])
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            definition_page(self.store, kind="EnvironmentInterface", cursor=cursor)

    def test_reading_empty_project_graph_does_not_create_a_store(self):
        self.assertEqual(definition_graph_page(self.store)["definitions"], [])
        self.assertFalse(self.store.exists())

    def test_graph_pages_pin_versions_and_verify_content(self):
        first = self.save_interface()
        second = self.save_interface(name="Next", base_version=first["ref"])
        page = definition_graph_page(self.store, limit=1)
        self.assertEqual(page["definitions"], [{**second, "base_ref": first["ref"]}])
        self.save_interface(name="Later")
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            definition_page(self.store, cursor=page["next_cursor"])
        remaining = definition_graph_page(self.store, cursor=page["next_cursor"])
        self.assertEqual(remaining["definitions"], [{**first, "base_ref": None}])
        self.assertFalse(remaining["has_more"])
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE versions SET spec=replace(spec, 'Next', 'Edited') WHERE id=?", (second["ref"],))
        with self.assertRaisesRegex(ValueError, "integrity"):
            definition_graph_page(self.store)

    def test_artifact_id_cannot_mix_formats_or_kinds(self):
        self.save_interface()
        with database(self.store) as db, transaction(db), self.assertRaisesRegex(ValueError, "another definition format"):
            persist_version(db, {"id": "empty-interface", "name": "Old", "kind": "environment", "dependencies": []})
        with self.assertRaisesRegex(ValueError, "different format or definition kind"):
            register_definition(self.store, {"$schema": DEFINITION_SCHEMA, "kind": "TaskSuite",
                                            "spec": {"name": "Empty suite", "instances": []}},
                                artifact_id="empty-interface")

    def test_inventory_verifies_declared_closure_and_only_returns_fixed_ids(self):
        source = self.root / "source"
        source.mkdir()
        member = source / "entry.py"
        member.write_text("raise RuntimeError('this source must not run')\n")
        alias = source / "duplicate"
        alias.write_bytes(member.read_bytes())
        declared = self.root / "restricted-input"
        declared.write_bytes(b"declared input")
        omitted = self.root / "not-part-of-this-definition"
        omitted.write_bytes(b"other input")
        program_source = freeze_directory(self.store, source)
        member_ref = freeze_file(self.store, member)
        declared_ref = freeze_file(self.store, declared)
        omitted_ref = freeze_file(self.store, omitted)
        program = {"source": program_source, "command": ["python", "entry.py"],
                   "options_schema": {"type": "null", "examples": [omitted_ref]}}
        declared_interface = self.save_interface()["ref"]
        environment = {"$schema": DEFINITION_SCHEMA, "kind": "Environment", "spec": {
            "environment_interface": declared_interface, "implementation": program,
            "mode": "connect", "config": {"declared": [declared_ref, member_ref], "bare": omitted_ref["ref"]},
            "backends": {"local": {"adapter": program, "config": None, "credentials": {"token": omitted_ref["ref"]}}},
        }}
        base = register_definition(self.store, environment, artifact_id="env")["ref"]
        environment["spec"]["config"] = None
        updated = register_definition(self.store, environment, artifact_id="env", base_version=base)["ref"]
        member.unlink()
        alias.unlink()
        declared.unlink()
        inventory = definition_dependency_inventory(self.store, [updated, declared_interface, updated])
        self.assertEqual(inventory, {
            "roots": sorted([updated, declared_interface]),
            "versions": sorted([base, updated, declared_interface]),
            "resources": sorted([program_source, member_ref, declared_ref], key=lambda item: item["ref"]),
        })
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"changed directory member", member_ref["ref"]))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            definition_dependency_inventory(self.store, [updated])

    def test_inventory_rejects_legacy_and_invalid_version_edges(self):
        known = self.save_interface()["ref"]
        with database(self.store) as db, transaction(db):
            legacy = persist_version(db, {"id": "old", "name": "Old", "kind": "environment", "dependencies": []})
            wrong_kind = persist_version(db, {"format": DEFINITION_RECORD_FORMAT, "id": "broken", "name": "Broken",
                "kind": "TaskSuite", "dependencies": [known], "document": {
                    "$schema": DEFINITION_SCHEMA, "kind": "TaskSuite", "spec": {"name": "Broken", "instances": [known]},
                }})
        cases = (([legacy], "not a definition-v1"), ([wrong_kind], "expected TaskInstance"),
                 (["v-" + "0" * 64], "Unknown definition"), ([], "nonempty"))
        for roots, issue in cases:
            with self.subTest(roots=roots), self.assertRaisesRegex(ValueError, issue):
                definition_dependency_inventory(self.store, roots)

    def test_complete_material_declarations_register_with_fixed_resources(self):
        """Registration stores program declarations; this does not test execution."""
        from optpilot.definition_resources import freeze_directory

        code = self.root / "code"
        code.mkdir()
        # These are deliberately non-runnable authoring fixtures. Registration
        # must never execute a declared command or claim adapter compatibility.
        (code / "README.txt").write_text("Storage fixture. Runtime implementation belongs to M2.\n")
        source = freeze_directory(self.store, code)
        index = json.loads((FIXTURES / "index.json").read_text())
        versions = {}

        def resolve_fixture(value):
            if isinstance(value, dict):
                if set(value) == {"class", "ref"} and value["class"] == "Directory":
                    return copy.deepcopy(source)
                return {key: resolve_fixture(child) for key, child in value.items()}
            if isinstance(value, list):
                return [resolve_fixture(child) for child in value]
            # The fixture author resolves its known aliases before saving;
            # register_definition itself never rewrites arbitrary JSON strings.
            return versions.get(value, value) if isinstance(value, str) else value

        for alias, filename in index["definitions"].items():
            document = resolve_fixture(json.loads((FIXTURES / filename).read_text()))
            saved = register_definition(self.store, document, artifact_id=alias)
            versions[alias] = saved["ref"]
            self.assertEqual(read_definition(self.store, saved["ref"])["document"], document)
        self.assertEqual(len(versions), 9)
        graph = definition_graph_page(self.store)["definitions"]
        self.assertEqual(len(graph), 9)
        self.assertEqual(len({node["kind"] for node in graph}), 8)
        by_name = {node["artifact_id"]: node for node in graph}
        for name in ("material-task/v1", "material-lab/v1"):
            self.assertEqual(by_name[name]["dependencies"], [versions["material-interface/v1"]])
        task = read_definition(self.store, versions["material-task/v1"])["document"]
        for bad_ref in (None, versions["material-lab/v1"], "v-" + "f" * 64):
            invalid = copy.deepcopy(task)
            if bad_ref:
                invalid["spec"]["environment_interface"] = bad_ref
            else:
                del invalid["spec"]["environment_interface"]
            with self.assertRaises(ValueError):
                register_definition(self.store, invalid, artifact_id="unbound")
        self.assertEqual(definition_graph_page(self.store)["definitions"], graph)
        result = read_definition(self.store, versions["material-evaluation/v1"])
        self.assertEqual(result["document"]["spec"]["participants"]["recipe_a"], versions["recipe-a/v1"])
        # Restarting a caller uses only SQLite content, not source files.
        (code / "README.txt").write_text("Changed source\n")
        self.assertEqual(read_definition(self.store, versions["material-evaluation/v1"]), result)
        # Cached declarations must still resolve and verify the current blobs.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE blobs SET bytes=? WHERE id=?", (b"corrupted source", source["ref"]))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            read_definition(self.store, versions["material-evaluation/v1"])


if __name__ == "__main__":
    unittest.main()
