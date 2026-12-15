"""A reviewed conversion preserves legacy inputs and can travel without them."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest

from optpilot import definition_bundle, experiment, legacy_candidate_conversion
from optpilot._experiment_store import read_database
from optpilot.cli import main
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}


class LegacyConversionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "ledger"
        project = self.root / "legacy"
        project.mkdir()
        manifest = project / "optpilot.experiment.yaml"
        manifest.write_text(
            """tasks:
  - id: old-task
    runner: manual
    decisionContract:
      format: parameters
      schema:
        keep: {valueType: int}
        fill: {valueType: string, default: 默认}
    metrics: [value]
candidates:
  - id: legacy-candidate
    name: Historical choice
    format: parameters
    value: {keep: 9007199254740993}
  - id: legacy-program
    format: program
    entrypoint: evaluator.py:evaluate
""",
            encoding="utf-8",
        )
        (project / "evaluator.py").write_text("raise RuntimeError('must not execute during conversion')\n")
        self.legacy = {v["artifactId"]: v["id"] for v in experiment.discover(project, self.store)["versions"]}
        self.value_schema = {
            "type": "object",
            "properties": {"keep": {"type": "integer"}, "fill": {"type": "string"}},
            "required": ["keep", "fill"],
            "additionalProperties": False,
        }
        functions = self.root / "functions"
        functions.mkdir()
        (functions / "evaluator.py").write_text("raise RuntimeError('must not execute during conversion')\n")
        source = freeze_directory(self.store, functions)
        self.function = {"source": source, "command": ["python", "evaluator.py"]}
        self.inputs = {
            "legacy_candidate": self.legacy["legacy-candidate"],
            "legacy_task": self.legacy["old-task"],
            "task": self.target_task("target"),
            "operation": "submit",
            "artifact_id": "converted",
        }

    def target_task(self, name, *, schema=None, mode="proactive"):
        interface = register_definition(
            self.store,
            document(
                "EnvironmentInterface",
                {
                    "operations": {
                        "submit": {
                            "arguments_schema": self.value_schema,
                            "result_schema": {"type": "null"},
                            "call_mode": mode,
                        }
                    },
                    "events": {},
                },
            ),
            artifact_id="interface-" + name,
        )["ref"]
        return register_definition(
            self.store,
            document(
                "Task",
                {
                    "environment_interface": interface,
                    "parameters": {"type": "null"},
                    "decisions": {
                        "choice": {
                            "operations": ["submit"],
                            "arguments_scope": self.function,
                            "value_schema": schema if schema is not None else self.value_schema,
                            "call_mode": mode,
                            "observe": {
                                "sources": {},
                                "project": self.function,
                                "schema": {"type": "null"},
                                "delivery": "continuous",
                            },
                        }
                    },
                    "context": {"sources": {}, "project": self.function, "schema": {"type": "null"}},
                    "score": {
                        "sources": {},
                        "compute": self.function,
                        "schema": {"type": "null"},
                        "interpretation": {"objectives": {}, "constraints": []},
                    },
                },
            ),
            artifact_id=name,
        )["ref"]

    def legacy_rows(self):
        with read_database(self.store) as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT * FROM versions WHERE artifact LIKE 'legacy-%' OR artifact='old-task' ORDER BY id"
                )
            ]

    def test_cli_preview_apply_and_definition_bundle_keep_exact_source_references(self):
        before = self.legacy_rows()
        args = [
            self.inputs["legacy_candidate"],
            "--legacy-task",
            self.inputs["legacy_task"],
            "--task",
            self.inputs["task"],
            "--operation",
            "submit",
            "--id",
            "converted",
            "--store",
            str(self.store),
        ]

        def invoke(action, *extra):
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                code = main(["definition", "convert-candidate", action, *args, *extra])
            self.assertEqual(code, 0, errors.getvalue())
            return json.loads(output.getvalue())

        plan = invoke("preview")
        self.assertEqual(plan["defaulted_parameters"], ["fill"])
        binding = plan["document"]["spec"]["implementations"][0]["bindings"]["choice"]
        self.assertEqual(binding["value"], {"keep": 9007199254740993, "fill": "默认"})
        self.assertEqual(binding["invoke"], {"when": "on_start", "operation": "submit"})
        with read_database(self.store) as db:
            self.assertIsNone(db.execute("SELECT id FROM versions WHERE id=?", (plan["ref"],)).fetchone())
        result = invoke("apply", "--plan-id", plan["plan_id"])
        self.assertEqual(result["version"]["ref"], plan["ref"])
        self.assertEqual(invoke("apply", "--plan-id", plan["plan_id"]), result)
        self.assertEqual(self.legacy_rows(), before)
        archive, restored = self.root / "archive.zip", self.root / "restored"
        definition_bundle.export(self.store, [plan["ref"]], archive)
        definition_bundle.import_bundle(archive, restored)
        copy = read_definition(restored, plan["ref"])
        self.assertEqual(copy["legacy_conversion"], plan["legacy_conversion"])
        self.assertEqual(copy["document"], plan["document"])
        with read_database(restored) as db:
            for original in self.legacy.values():
                self.assertIsNone(db.execute("SELECT id FROM versions WHERE id=?", (original,)).fetchone())

    def test_refuses_unreviewed_or_unsupported_conversion_without_saving(self):
        plan = legacy_candidate_conversion.preview(self.store, **self.inputs)
        with self.assertRaisesRegex(ValueError, "differs from the reviewed plan"):
            legacy_candidate_conversion.apply(
                self.store, **{**self.inputs, "artifact_id": "another"}, plan_id=plan["plan_id"]
            )
        with self.assertRaisesRegex(ValueError, "Program and agent"):
            legacy_candidate_conversion.preview(
                self.store, **{**self.inputs, "legacy_candidate": self.legacy["legacy-program"]}
            )
        for source, overrides in (
            ("proactive", {"task": self.target_task("requested", mode="on_request")}),
            ("fixed Candidate value", {"task": self.target_task("incompatible", schema={"type": "integer"})}),
            ("different format", {"artifact_id": "legacy-candidate"}),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, source):
                legacy_candidate_conversion.preview(self.store, **{**self.inputs, **overrides})
        with read_database(self.store) as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM versions WHERE artifact IN ('another','converted')").fetchone()
            )
