"""Definition validation is available through the installed CLI without execution."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import os
from unittest.mock import patch
import unittest

from optpilot.cli import main


class DefinitionCliTest(unittest.TestCase):
    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = main(args)
        return code, output.getvalue(), errors.getvalue()

    def test_desktop_only_accepts_definitions_in_project_store(self):
        from optpilot._experiment_store import database, persist_version
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "project"
            self.assertEqual(self.invoke("init", str(project))[0], 0)
            store = project / ".optpilot" / "experiments"
            with database(store) as db, self.assertRaisesRegex(ValueError, "EnvironmentInterface"):
                persist_version(db, {"id": "legacy", "kind": "task"})
            from optpilot import experiment
            with self.assertRaisesRegex(ValueError, "EnvironmentInterface"):
                experiment.discover(project, Path(temp) / "outside")
            with patch.dict(os.environ, OPTPILOT_PROJECT_FORMAT="definition-v1", OPTPILOT_EXPERIMENT_STORE=str(store)):
                with self.assertRaises(SystemExit):
                    self.invoke("experiment", "save")
                self.assertEqual(self.invoke("definition", "graph", "--store", temp)[0], 1)
                code, result, _ = self.invoke("definition", "graph", "--store", str(store))
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(result)["definitions"], [])

    def test_validate_does_not_resolve_resources_or_create_store(self):
        document = {
            "$schema": "https://optpilot.io/schemas/definition-v1.schema.json",
            "kind": "Environment",
            "spec": {
                "environment_interface": "unresolved-interface/v1",
                "implementation": {
                    "source": {"class": "Directory", "ref": "unresolved-source/v1"},
                    "command": ["nonexistent-executable", "must-not-run"],
                    "options_schema": {"type": "null"},
                },
                "mode": "create", "config": {}, "backends": {},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "environment.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            code, output, errors = self.invoke("definition", "validate", str(path), "--json")
            self.assertEqual(code, 0, output + errors)
            self.assertTrue(json.loads(output)["valid"])
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_duplicate_keys_and_non_json_numbers_are_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            for raw in ('{"kind":"Task","kind":"Candidate"}', '{"value":NaN}', '{"value":1e999}'):
                with self.subTest(raw=raw):
                    path.write_text(raw, encoding="utf-8")
                    code, output, errors = self.invoke("definition", "validate", str(path), "--json")
                    self.assertEqual(code, 1, errors)
                    result = json.loads(output)
                    self.assertFalse(result["valid"])
                    self.assertTrue(result["errors"])

    def test_future_format_is_not_accepted_as_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "future.json"
            path.write_text(json.dumps({"$schema": "https://optpilot.io/schemas/definition-v2.schema.json",
                                        "kind": "TaskSuite", "spec": {"name": "x", "instances": []}}))
            code, output, errors = self.invoke("definition", "validate", str(path), "--json")
            self.assertEqual(code, 1, errors)
            self.assertFalse(json.loads(output)["valid"])

    def test_missing_input_keeps_machine_readable_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.json"
            code, output, errors = self.invoke("definition", "validate", str(path), "--json")
            self.assertEqual(code, 1)
            self.assertEqual(errors, "")
            result = json.loads(output)
            self.assertFalse(result["valid"])
            self.assertEqual(result["path"], str(path))
            self.assertTrue(result["errors"])

    def test_schema_commands_keep_legacy_default(self):
        code, output, errors = self.invoke("schema")
        self.assertEqual(code, 0, errors)
        self.assertIn("tasks", json.loads(output)["properties"])
        for name, filename in (("definition", "definition-v1.schema.json"),
                               ("common", "abstraction-common-v1.schema.json"),
                               ("directory", "directory-manifest-v1.schema.json")):
            code, output, errors = self.invoke("definition", "schema", "--name", name)
            self.assertEqual(code, 0, errors)
            self.assertEqual(json.loads(output)["$id"], "https://optpilot.io/schemas/" + filename)

    def test_capabilities_declare_bounded_local_evaluation_api(self):
        code, output, errors = self.invoke("definition", "capabilities")
        self.assertEqual(code, 0, errors)
        capabilities = json.loads(output)
        self.assertEqual(capabilities["format"], "optpilot.contract-capabilities.v1")
        self.assertEqual(capabilities["capabilities"], [
            "definition.validate", "definition.validate_links", "definition.save", "definition.create", "definition.read", "definition.page",
            "definition.relations.page", "definition.graph.page",
            "resource.freeze", "resource.read", "resource.materialize",
            "definition.bundle.export", "definition.bundle.inspect", "definition.bundle.import",
            "definition.convert_candidate.preview", "definition.convert_candidate.apply",
            "runtime_settings.validate", "evaluation.preflight", "evaluation.page", "evaluation.report",
            "evaluation.requests", "evaluation.activity.page", "evaluation.activity.detail", "evaluation.activity.measurement.page",
            "evaluation.search.overview", "evaluation.search.page", "evaluation.search.detail",
            "evaluation.shared.page", "evaluation.shared.preflight",
            "evaluation.local", "evaluation.local.shared",
        ])
        self.assertNotIn("RuntimeSettings", capabilities["definition_kinds"])
        self.assertEqual(capabilities["configuration_kinds"], ["RuntimeSettings"])

    def test_save_show_and_link_validation_use_fixed_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "interface.json"
            document = {"$schema": "https://optpilot.io/schemas/definition-v1.schema.json",
                        "kind": "EnvironmentInterface", "spec": {"operations": {}, "events": {}}}
            path.write_text(json.dumps(document))
            store = str(Path(directory) / "ledger")
            code, output, errors = self.invoke("definition", "save", str(path), "--store", store, "--id", "interface")
            self.assertEqual(code, 0, errors)
            ref = json.loads(output)["ref"]
            code, output, errors = self.invoke("definition", "show", ref, "--store", store)
            self.assertEqual(code, 0, errors)
            self.assertEqual(json.loads(output)["document"], document)
            path.write_text(json.dumps({"$schema": document["$schema"], "kind": "TaskSuite",
                                        "spec": {"name": "Wrong type", "instances": [ref]}}))
            code, output, errors = self.invoke("definition", "validate", str(path), "--store", store, "--json")
            self.assertEqual(code, 1, errors)
            self.assertIn("TaskInstance", output)
            self.assertFalse(json.loads(output)["valid"])

    def test_freeze_file_and_directory_print_article_references(self):
        from optpilot.definition_resources import read_directory, read_file

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "input.txt").write_text("fixed input")
            store = str(root / "store")
            code, output, errors = self.invoke("definition", "freeze", str(source / "input.txt"), "--store", store)
            self.assertEqual(code, 0, errors)
            file_ref = json.loads(output)
            self.assertEqual(file_ref["class"], "File")
            self.assertEqual(read_file(store, file_ref), b"fixed input")
            code, output, errors = self.invoke("definition", "freeze", str(source), "--store", store)
            self.assertEqual(code, 0, errors)
            directory_ref = json.loads(output)
            self.assertEqual(directory_ref["class"], "Directory")
            self.assertEqual(read_directory(store, directory_ref)["entries"][0]["blob"], file_ref["ref"])


if __name__ == "__main__":
    unittest.main()
