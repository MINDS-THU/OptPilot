"""Static v1 definition contracts follow the authoritative abstraction article."""

from __future__ import annotations

from copy import deepcopy
from importlib import resources
import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator
from referencing import Registry, Resource


DEFINITION_URI = "https://optpilot.io/schemas/definition-v1.schema.json"
COMMON_URI = "https://optpilot.io/schemas/abstraction-common-v1.schema.json"
ROOT = Path(__file__).resolve().parents[2]
FUNCTION = {"source": {"class": "Directory", "ref": "functions/v1"}, "command": ["python", "functions.py"]}
PROGRAM = {**FUNCTION, "options_schema": {"type": "null"}}
PROJECTION = {"sources": {}, "project": FUNCTION, "schema": {"type": "null"}}
DECISION = {
    "operations": ["operate"],
    "arguments_scope": FUNCTION,
    "value_schema": True,
    "call_mode": "both",
    "observe": PROJECTION,
}
VALUE_BINDING = {"kind": "value", "decision": "act", "value": None, "invoke": {"when": "on_request"}}
PROGRAM_BINDING = {"kind": "program", "decisions": ["act"], "program": PROGRAM, "options": None}
BACKEND = {"adapter": PROGRAM, "config": None, "credentials": {}}
SCORE = {"sources": {}, "compute": FUNCTION, "schema": True, "interpretation": {"objectives": {}, "constraints": []}}
SCHEDULE = {"at_start": True}
REWARD = {"sources": {}, "compute": FUNCTION, "schema": True, "schedule": SCHEDULE, "recipients": ["act"]}
STOP = {"sources": {}, "compute": FUNCTION, "schedule": SCHEDULE}
BACKGROUND_PROGRAM = {"program": PROGRAM, "options": None, "decision": DECISION, "context": PROJECTION}


def document(kind: str, spec: dict) -> dict:
    return {"$schema": DEFINITION_URI, "kind": kind, "spec": deepcopy(spec)}


def record_source(kind: str = "events", window: str = "measurement") -> dict:
    return {"kind": kind, "name": "updated", "take": "history", "window": window}


class DefinitionSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        schema_root = resources.files("optpilot.schemas")
        documents = [
            json.loads(schema_root.joinpath(name).read_text(encoding="utf-8"))
            for name in ("definition-v1.schema.json", "abstraction-common-v1.schema.json")
        ]
        cls.schema = documents[0]
        cls.registry = Registry().with_resources(
            (schema["$id"], Resource.from_contents(schema)) for schema in documents
        )
        for schema in documents:
            Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(cls.schema, registry=cls.registry)
        cls.payloads = {
            "EnvironmentInterface": {"operations": {}, "events": {}},
            "Environment": {
                "environment_interface": "interface/v1", "implementation": PROGRAM,
                "mode": "create", "config": None, "backends": {},
            },
            "Task": {
                "environment_interface": "interface/v1", "parameters": True,
                "decisions": {"act": DECISION}, "context": PROJECTION, "score": SCORE,
            },
            "TaskInstance": {
                "task": "task/v1", "parameters": None,
                "background": {"prepare": [], "checks": [], "programs": {}},
            },
            "Candidate": {"implementations": [{"task": "task/v1", "bindings": {"fixed": VALUE_BINDING}}]},
            "CandidateGenerator": {"program": PROGRAM, "options": None},
            "TaskSuite": {"name": "suite", "instances": []},
            "Evaluation": {
                "instances": [], "participants": {}, "assignments": [], "procedure": PROGRAM,
                "procedure_options": None, "environments": {}, "permissions": FUNCTION,
                "trials": {}, "budget": {"limits": []}, "report": {},
            },
            "RuntimeSettings": {"backends": {}, "participants": {}},
        }

    def assert_valid(self, kind: str, spec: dict) -> None:
        errors = list(self.validator.iter_errors(document(kind, spec)))
        self.assertEqual([], errors, "\n".join(error.message for error in errors))

    def assert_invalid(self, kind: str, spec: dict) -> None:
        self.assertFalse(self.validator.is_valid(document(kind, spec)))

    def payload_validator(self, name: str) -> Draft202012Validator:
        return Draft202012Validator({"$ref": f"{DEFINITION_URI}#/$defs/{name}"}, registry=self.registry)

    def test_all_article_objects_and_runtime_in_material_example_validate(self) -> None:
        example = json.loads((ROOT / "docs/design/abstraction/material-example.json").read_text(encoding="utf-8"))
        for version, item in example["objects"].items():
            with self.subTest(version=version):
                self.assert_valid(item["type"], item["value"])
        self.assert_valid("RuntimeSettings", example["runtime"])

    def test_each_document_kind_has_a_named_payload_definition(self) -> None:
        self.assertEqual(set(self.payloads), set(self.schema["properties"]["kind"]["enum"]))
        for kind, spec in self.payloads.items():
            with self.subTest(kind=kind):
                self.assertIn(kind, self.schema["$defs"])
                self.assert_valid(kind, spec)

    def test_envelope_requires_explicit_schema_kind_and_spec(self) -> None:
        valid = document("TaskSuite", self.payloads["TaskSuite"])
        for key in valid:
            with self.subTest(missing=key):
                changed = deepcopy(valid)
                del changed[key]
                self.assertFalse(self.validator.is_valid(changed))
        for changed in (
            {**valid, "$schema": DEFINITION_URI.replace("v1", "v2")},
            {**valid, "kind": "task_suite"},
            {**valid, "kind": "Study"},
            {**valid, "spec": []},
            {**valid, "name": "extra envelope field"},
        ):
            with self.subTest(changed=changed):
                self.assertFalse(self.validator.is_valid(changed))

    def test_document_payloads_require_article_fields_and_are_closed(self) -> None:
        for kind, spec in self.payloads.items():
            for key in self.schema["$defs"][kind]["required"]:
                with self.subTest(kind=kind, missing=key):
                    changed = deepcopy(spec)
                    del changed[key]
                    self.assert_invalid(kind, changed)
            with self.subTest(kind=kind, extra=True):
                self.assert_invalid(kind, {**spec, "unexpected": None})

    def test_nested_structures_require_article_fields_and_are_closed(self) -> None:
        examples = {
            "Operation": {"arguments_schema": True, "result_schema": True, "call_mode": "both"},
            "Event": {"schema": True},
            "Decision": DECISION,
            "Background": {"prepare": [], "checks": [], "programs": {}},
            "PreparationCall": {"operation": "operate", "arguments": None},
            "ConditionCheck": {"sources": {}, "compute": FUNCTION},
            "BackgroundProgram": BACKGROUND_PROGRAM,
            "CandidateImplementation": {"task": "task/v1", "bindings": {}},
            "ValueBinding": VALUE_BINDING,
            "ProgramBinding": PROGRAM_BINDING,
            "Assignment": {"participant": "agent", "instances": ["instance/v1"]},
            "TrialGrant": {"instances": [], "feedback": FUNCTION, "feedback_schema": True},
            "Budget": {"limits": []},
            "BudgetLimit": {"meter": "trial_count", "limit": 0, "enforcement": "hard"},
            "ReportDefinition": {},
            "ParticipantRuntime": {},
        }
        for name, example in examples.items():
            validator = self.payload_validator(name)
            with self.subTest(structure=name):
                self.assertTrue(validator.is_valid(example))
                self.assertFalse(validator.is_valid({**example, "unexpected": None}))
            for field in self.schema["$defs"][name]["required"]:
                with self.subTest(structure=name, missing=field):
                    changed = deepcopy(example)
                    del changed[field]
                    self.assertFalse(validator.is_valid(changed))

    def test_operation_request_schema_is_only_allowed_for_request_modes(self) -> None:
        validator = self.payload_validator("Operation")
        for mode in ("proactive", "on_request", "both"):
            operation = {"arguments_schema": True, "result_schema": False, "call_mode": mode}
            with self.subTest(mode=mode):
                self.assertTrue(validator.is_valid(operation))
                operation["request_data_schema"] = {"type": "null"}
                self.assertEqual(mode != "proactive", validator.is_valid(operation))
        self.assertFalse(validator.is_valid({"arguments_schema": True, "result_schema": True, "call_mode": "automatic"}))

    def test_source_references_interface_fixture_is_structurally_valid_and_closed(self) -> None:
        fixture = json.loads((ROOT / "tests/fixtures/definition-v1/source-references/interface.json").read_text())
        self.assert_valid("EnvironmentInterface", fixture)
        changed = deepcopy(fixture)
        changed["events"]["cargo_loaded"]["source_references"][0]["unexpected"] = True
        self.assert_invalid("EnvironmentInterface", changed)

    def test_fixed_value_invocation_has_conditional_operation(self) -> None:
        validator = self.payload_validator("ValueBinding")
        for invoke in ({"when": "on_request"}, {"when": "on_start", "operation": "operate"}):
            with self.subTest(invoke=invoke):
                self.assertTrue(validator.is_valid({**VALUE_BINDING, "invoke": invoke}))
        for invoke in (
            {"when": "on_start"}, {"when": "on_request", "operation": "operate"},
            {"when": "timer"}, {"when": "on_start", "operation": "operate", "after": 1},
        ):
            with self.subTest(invoke=invoke):
                self.assertFalse(validator.is_valid({**VALUE_BINDING, "invoke": invoke}))

    def test_candidate_supports_fixed_program_and_mixed_bindings(self) -> None:
        for bindings in ({"fixed": VALUE_BINDING}, {"runner": PROGRAM_BINDING}, {"fixed": VALUE_BINDING, "runner": PROGRAM_BINDING}):
            with self.subTest(bindings=bindings):
                self.assert_valid("Candidate", {"implementations": [{"task": "task/v1", "bindings": bindings}]})
        self.assert_invalid("Candidate", {"implementations": []})
        self.assertFalse(self.payload_validator("ProgramBinding").is_valid({**PROGRAM_BINDING, "decisions": []}))
        self.assertFalse(self.payload_validator("Binding").is_valid({**PROGRAM_BINDING, "value": None}))
        self.assertFalse(self.payload_validator("Binding").is_valid({**VALUE_BINDING, "program": PROGRAM}))

    def test_only_explicit_nonempty_and_unique_constraints_are_imposed(self) -> None:
        task = deepcopy(self.payloads["Task"])
        task["decisions"] = {}
        self.assert_invalid("Task", task)
        for operations in ([], ["operate", "operate"]):
            with self.subTest(operations=operations):
                self.assertFalse(self.payload_validator("Decision").is_valid({**DECISION, "operations": operations}))
        self.assertFalse(self.payload_validator("Assignment").is_valid({"participant": "agent", "instances": []}))
        # These lists are explicitly allowed to be empty, or have no stated minimum.
        for kind in ("EnvironmentInterface", "TaskSuite", "Evaluation", "RuntimeSettings"):
            self.assert_valid(kind, self.payloads[kind])
        self.assertTrue(self.payload_validator("TrialGrant").is_valid({"instances": [], "feedback": FUNCTION, "feedback_schema": True}))
        self.assertTrue(self.payload_validator("CandidateImplementation").is_valid({"task": "task/v1", "bindings": {}}))

    def test_data_fields_accept_arbitrary_json_without_inventing_business_constraints(self) -> None:
        for value in (None, False, 0, "", [], {}, {"class": "business-value", "type": "business-type"}):
            with self.subTest(value=value):
                self.assert_valid("TaskInstance", {**self.payloads["TaskInstance"], "parameters": value})
                self.assert_valid("CandidateGenerator", {"program": PROGRAM, "options": value})
                self.assertTrue(self.payload_validator("ValueBinding").is_valid({**VALUE_BINDING, "value": value}))

    def test_definition_references_are_nonempty_strings_without_io(self) -> None:
        # Existence and referenced object types are resolved by the version store, not this schema.
        self.assert_valid("TaskSuite", {"name": "suite", "instances": ["unresolved-but-fixed/v1"]})
        for reference in ("", None, {"ref": "instance/v1"}):
            with self.subTest(reference=reference):
                self.assert_invalid("TaskSuite", {"name": "suite", "instances": [reference]})

    def test_response_sources_only_read_parameters_or_feedback(self) -> None:
        validator = self.payload_validator("ResponseProjection")
        for source in ({"kind": "parameters"}, {"kind": "feedback"}):
            self.assertTrue(validator.is_valid({**PROJECTION, "sources": {"value": source}}))
        for source in ({"kind": "request"}, record_source(), record_source("calls")):
            with self.subTest(source=source):
                self.assertFalse(validator.is_valid({**PROJECTION, "sources": {"value": source}}))

    def test_feedback_and_interval_are_excluded_from_unscheduled_contexts(self) -> None:
        examples = {"ContextProjection": PROJECTION, "DecisionObservation": PROJECTION, "TaskScore": SCORE}
        for name, example in examples.items():
            validator = self.payload_validator(name)
            for source in ({"kind": "feedback"}, record_source(window="interval")):
                with self.subTest(structure=name, source=source):
                    self.assertFalse(validator.is_valid({**example, "sources": {"value": source}}))
            self.assertTrue(validator.is_valid({**example, "sources": {"value": record_source()}}))

    def test_scheduled_calculations_allow_interval_but_not_feedback(self) -> None:
        for name, example in (("TaskReward", REWARD), ("TaskStop", STOP)):
            validator = self.payload_validator(name)
            with self.subTest(structure=name):
                self.assertTrue(validator.is_valid({**example, "sources": {"value": record_source(window="interval")}}))
                self.assertFalse(validator.is_valid({**example, "sources": {"value": {"kind": "feedback"}}}))

    def test_condition_checks_use_system_sources_even_when_scheduled(self) -> None:
        validator = self.payload_validator("ConditionCheck")
        for schedule in ({}, {"schedule": SCHEDULE}):
            for window in ("system", "measurement", "interval"):
                check = {"sources": {"value": record_source(window=window)}, "compute": FUNCTION, **schedule}
                with self.subTest(schedule=schedule, window=window):
                    self.assertEqual(window == "system", validator.is_valid(check))
            self.assertTrue(validator.is_valid({"sources": {}, "compute": FUNCTION, **schedule}))
            self.assertFalse(validator.is_valid({"sources": {"value": {"kind": "feedback"}}, "compute": FUNCTION, **schedule}))

    def test_binding_discriminator_preserves_nested_error_paths(self) -> None:
        binding = deepcopy(PROGRAM_BINDING)
        binding["program"]["command"] = "python"
        candidate = {"implementations": [{"task": "task/v1", "bindings": {"runner": binding}}]}
        errors = list(self.validator.iter_errors(document("Candidate", candidate)))
        self.assertEqual(1, len(errors))
        self.assertEqual(
            ["spec", "implementations", 0, "bindings", "runner", "program", "command"],
            list(errors[0].absolute_path),
        )

    def test_background_context_record_sources_use_system_window(self) -> None:
        validator = self.payload_validator("BackgroundContext")
        self.assertTrue(validator.is_valid(PROJECTION))
        for window in ("system", "measurement", "interval"):
            with self.subTest(window=window):
                self.assertEqual(window == "system", validator.is_valid({**PROJECTION, "sources": {"value": record_source(window=window)}}))

    def test_report_aggregate_and_schema_are_declared_together(self) -> None:
        validator = self.payload_validator("ReportDefinition")
        self.assertTrue(validator.is_valid({}))
        self.assertTrue(validator.is_valid({"aggregate": FUNCTION, "schema": True}))
        self.assertFalse(validator.is_valid({"aggregate": FUNCTION}))
        self.assertFalse(validator.is_valid({"schema": True}))

    def test_budget_limits_require_nonnegative_number_and_known_enforcement(self) -> None:
        validator = self.payload_validator("BudgetLimit")
        for enforcement in ("hard", "admission"):
            for limit in (0, 0.5, 3):
                self.assertTrue(validator.is_valid({"meter": "registered_meter", "limit": limit, "enforcement": enforcement}))
        for limit in (-1, "2", True):
            self.assertFalse(validator.is_valid({"meter": "trial_count", "limit": limit, "enforcement": "hard"}))
        self.assertFalse(validator.is_valid({"meter": "trial_count", "limit": 1, "enforcement": "soft"}))

    def test_runtime_participant_choices_and_backend_shapes(self) -> None:
        for participant in ({}, {"candidate": "cpu"}, {"generator": "cpu"}, {"candidate": "cpu", "generator": "cpu"}):
            with self.subTest(participant=participant):
                self.assert_valid("RuntimeSettings", {"backends": {"cpu": BACKEND}, "participants": {"agent": participant}})
        self.assert_invalid("RuntimeSettings", {"backends": {"cpu": PROGRAM}, "participants": {}})
        self.assert_invalid("RuntimeSettings", {"backends": {}, "participants": {"agent": {"candidate": None}}})


if __name__ == "__main__":
    unittest.main()
