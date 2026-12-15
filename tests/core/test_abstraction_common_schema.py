"""Static contracts shared by the authored abstraction v1 definitions."""

from __future__ import annotations

from copy import deepcopy
from importlib import resources
import json
import unittest

from jsonschema import Draft202012Validator
from referencing import Registry, Resource


SCHEMA_ID = "https://optpilot.io/schemas/abstraction-common-v1.schema.json"
FUNCTION = {
    "source": {"class": "Directory", "ref": "functions/v1"},
    "command": ["python", "functions.py", "project_null"],
}
PROGRAM = {**FUNCTION, "options_schema": {"type": "null"}}
PROJECTION = {"sources": {}, "project": FUNCTION, "schema": {"type": "null"}}


class AbstractionCommonSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(
            resources.files("optpilot.schemas")
            .joinpath("abstraction-common-v1.schema.json")
            .read_text(encoding="utf-8")
        )
        cls.registry = Registry().with_resource(SCHEMA_ID, Resource.from_contents(cls.schema))

    def assert_valid(self, definition: str, value: object) -> None:
        validator = Draft202012Validator(
            {"$ref": f"{SCHEMA_ID}#/$defs/{definition}"}, registry=self.registry
        )
        errors = list(validator.iter_errors(value))
        self.assertEqual(errors, [], "; ".join(error.message for error in errors))

    def assert_invalid(self, definition: str, value: object) -> None:
        validator = Draft202012Validator(
            {"$ref": f"{SCHEMA_ID}#/$defs/{definition}"}, registry=self.registry
        )
        self.assertFalse(validator.is_valid(value), f"{definition} unexpectedly accepted {value!r}")

    def test_shared_schema_is_valid_draft_2020_12(self) -> None:
        self.assertEqual(self.schema["$id"], SCHEMA_ID)
        self.assertEqual(self.schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        Draft202012Validator.check_schema(self.schema)

    def test_resource_references_preserve_file_and_directory_distinction(self) -> None:
        for definition, resource_class in (("FileRef", "File"), ("DirectoryRef", "Directory")):
            with self.subTest(definition=definition):
                reference = {"class": resource_class, "ref": "resource/v1"}
                self.assert_valid(definition, reference)
                self.assert_invalid(definition, {**reference, "ref": ""})
                self.assert_invalid(definition, {**reference, "ref": None})
                self.assert_invalid(definition, {**reference, "path": "mutable/local/path"})
                other_class = "Directory" if resource_class == "File" else "File"
                self.assert_invalid(definition, {**reference, "class": other_class})
        self.assert_valid("VersionRef", "task/v1")
        self.assert_invalid("VersionRef", "")
        self.assert_invalid("VersionRef", {"ref": "task/v1"})

    def test_program_and_function_contracts_are_distinct(self) -> None:
        self.assert_valid("FunctionRef", FUNCTION)
        self.assert_valid("ProgramRef", PROGRAM)
        self.assert_invalid("FunctionRef", PROGRAM)
        self.assert_invalid("ProgramRef", FUNCTION)
        for definition, value in (("FunctionRef", FUNCTION), ("ProgramRef", PROGRAM)):
            with self.subTest(definition=definition):
                self.assert_invalid(definition, {**value, "source": {"class": "File", "ref": "code/v1"}})
                self.assert_invalid(definition, {**value, "command": []})
                self.assert_invalid(definition, {**value, "command": "python functions.py"})
                self.assert_invalid(definition, {**value, "command": ["python", 1]})
                self.assert_valid(definition, {**value, "command": ["python", "-c", ""]})

    def test_system_clock_threshold_is_only_a_one_second_stop_rule(self) -> None:
        rule = {"kind": "elapsed_system_time_at_least", "version": 1}
        sources = {"seconds": {"kind": "parameters", "pointer": "/horizon_seconds"}}
        schedule = {"every": {"clock": "system", "seconds": 1}}
        stop = {"compute": rule, "sources": sources, "schedule": schedule}
        self.assert_valid("Stop", stop)
        self.assert_valid("Stop", {**stop, "compute": FUNCTION, "schedule": {"at_start": True}})
        self.assert_invalid("FunctionRef", rule)
        for changed in (
            {"compute": {**rule, "version": 2}},
            {"compute": {**rule, **FUNCTION}},
            {"schedule": {"every": {"clock": "wall", "seconds": 1}}},
            {"schedule": {"every": {"clock": "system", "seconds": 2}}},
            {"schedule": {**schedule, "at_start": True}},
            {"sources": {}},
            {"sources": {"seconds": {"kind": "request"}}},
            {"sources": {"seconds": {"kind": "parameters", "missing": "pass"}}},
        ):
            with self.subTest(changed=changed):
                self.assert_invalid("Stop", {**stop, **changed})

    def test_embedded_schemas_accept_objects_and_boolean_schemas(self) -> None:
        for value in ({}, {"type": "null"}, True, False):
            with self.subTest(value=value):
                self.assert_valid("JSONSchema", value)
                self.assert_valid("ProgramRef", {**PROGRAM, "options_schema": value})
        for value in (None, 0, "number", []):
            with self.subTest(value=value):
                self.assert_invalid("JSONSchema", value)

    def test_boundary_requires_explicit_system_time_even_when_unknown(self) -> None:
        boundary = {"position": 0, "wall_time": -1.5, "system_time": None}
        self.assert_valid("Boundary", boundary)
        self.assert_valid("Boundary", {**boundary, "system_time": 0})
        for key in boundary:
            with self.subTest(missing=key):
                self.assert_invalid("Boundary", {name: value for name, value in boundary.items() if name != key})
        for position in (-1, 0.5, True):
            with self.subTest(position=position):
                self.assert_invalid("Boundary", {**boundary, "position": position})
        self.assert_invalid("Boundary", {**boundary, "wall_time": None})
        self.assert_invalid("Boundary", {**boundary, "system_time": False})
        self.assert_invalid("Boundary", {**boundary, "system_id": "not-a-boundary-field"})

    def test_backend_configuration_is_business_json_and_credentials_are_references(self) -> None:
        binding = {"adapter": PROGRAM, "config": None, "credentials": {}}
        self.assert_valid("BackendBinding", binding)
        self.assert_valid("BackendBinding", {**binding, "config": [False, {"workers": 2}]})
        self.assert_valid("BackendBinding", {**binding, "credentials": {"token": "credential-store/ref"}})
        self.assert_invalid("BackendBinding", {**binding, "credentials": None})
        self.assert_invalid("BackendBinding", {**binding, "credentials": {"token": {"secret": "value"}}})
        self.assert_invalid("BackendBinding", {"adapter": PROGRAM, "credentials": {}})

    def test_source_unions_only_accept_fields_defined_for_their_kind(self) -> None:
        self.assert_valid("Sources", {})
        for kind in ("parameters", "request", "feedback"):
            with self.subTest(kind=kind):
                self.assert_valid("Sources", {"input": {"kind": kind}})
                self.assert_valid("Source", {"kind": kind, "pointer": "/target", "missing": "pass"})
                self.assert_invalid("Source", {"kind": kind, "origin": "measurement"})
                self.assert_invalid("Source", {"kind": kind, "window": "system"})
                self.assert_invalid("Source", {"kind": kind, "pointer": None})
        for kind in ("events", "calls"):
            source = {"kind": kind, "name": "reading", "take": "history", "window": "measurement"}
            with self.subTest(kind=kind):
                self.assert_valid("Source", source)
                self.assert_valid("Source", {**source, "take": "latest", "window": "system", "missing": "error"})
                self.assert_valid("Source", {**source, "window": "interval"})
                self.assert_invalid("Source", {**source, "pointer": "/value"})
                self.assert_invalid("Source", {**source, "take": "all"})
                self.assert_invalid("Source", {**source, "window": None})
                for key in ("name", "take", "window"):
                    self.assert_invalid("Source", {name: value for name, value in source.items() if name != key})
            with_origin = {**source, "origin": "system"}
            if kind == "calls":
                self.assert_valid("Source", with_origin)
            else:
                self.assert_invalid("Source", with_origin)
        self.assert_invalid("Sources", {"input": {"kind": "unknown"}})

    def test_json_pointers_validate_escaping_and_allow_root(self) -> None:
        for pointer in ("", "/", "/target", "/a~0b/c~1d/0", "/newline\n", "/~01", "/\u4e2d\u6587"):
            with self.subTest(pointer=pointer):
                self.assert_valid("JSONPointer", pointer)
        for pointer in ("target", "#/target", "/~", "/~2", "\n", "\ntarget"):
            with self.subTest(pointer=pointer):
                self.assert_invalid("JSONPointer", pointer)

    def test_delivery_is_only_an_observation_field(self) -> None:
        self.assert_valid("Projection", PROJECTION)
        self.assert_valid("Observation", PROJECTION)
        for delivery in ("on_request", "continuous"):
            value = {**PROJECTION, "delivery": delivery}
            self.assert_valid("Observation", value)
            self.assert_invalid("Projection", value)
        self.assert_invalid("Observation", {**PROJECTION, "delivery": None})
        self.assert_invalid("Projection", {**PROJECTION, "sources": None})

    def test_schedule_requires_an_effective_trigger(self) -> None:
        for schedule in (
            {"at_start": True},
            {"at_end": True},
            {"on": [{"kind": "call", "name": "run"}]},
            {"every": {"clock": "system", "seconds": 0.1}},
            {"every": {"clock": "wall", "seconds": 60}, "on": [], "at_start": False, "at_end": False},
        ):
            with self.subTest(schedule=schedule):
                self.assert_valid("Schedule", schedule)
        for schedule in (
            {}, {"on": []}, {"at_start": False}, {"at_end": False},
            {"on": [], "at_start": False, "at_end": False},
            {"at_start": None}, {"at_start": 1}, {"on": None},
            {"every": {"clock": "wall", "seconds": 0}},
            {"every": {"clock": "wall", "seconds": -1}},
            {"every": {"clock": "wall", "seconds": True}},
            {"every": {"clock": "system", "seconds": 1, "timezone": "UTC"}},
        ):
            with self.subTest(schedule=schedule):
                self.assert_invalid("Schedule", schedule)

    def test_trigger_origin_is_only_for_calls(self) -> None:
        for kind in ("event", "request", "call"):
            with self.subTest(kind=kind):
                trigger = {"kind": kind, "name": "operation-or-event"}
                self.assert_valid("Trigger", trigger)
                self.assert_invalid("Trigger", {"kind": kind})
                with_origin = {**trigger, "origin": "system"}
                if kind == "call":
                    self.assert_valid("Trigger", with_origin)
                else:
                    self.assert_invalid("Trigger", with_origin)

    def test_stop_cannot_trigger_at_end(self) -> None:
        stop = {"sources": {}, "compute": FUNCTION, "schedule": {"at_start": True}}
        self.assert_valid("Stop", stop)
        self.assert_valid("Stop", {**stop, "schedule": {"at_start": True, "at_end": False}})
        self.assert_invalid("Stop", {**stop, "schedule": {"at_start": True, "at_end": True}})
        self.assert_invalid("Stop", {**stop, "schedule": {"at_end": True}})
        self.assert_invalid("Stop", {**stop, "schema": {"type": "boolean"}})

    def test_score_interpretation_and_reward_recipients(self) -> None:
        score = {
            "sources": {}, "compute": FUNCTION, "schema": True,
            "interpretation": {"objectives": {}, "constraints": []},
        }
        self.assert_valid("Score", score)
        self.assert_valid("ScoreInterpretation", {"objectives": {"": "maximize"}, "constraints": ["/gap", "/gap"]})
        self.assert_invalid("ScoreInterpretation", {"objectives": {"value": "maximize"}, "constraints": []})
        self.assert_invalid("ScoreInterpretation", {"objectives": {"/value": "maximum"}, "constraints": []})
        self.assert_invalid("ScoreInterpretation", {"objectives": {}, "constraints": ["invalid"]})
        reward = {"sources": {}, "compute": FUNCTION, "schema": False, "schedule": {"at_end": True}, "recipients": ["dispatch"]}
        self.assert_valid("Reward", reward)
        self.assert_invalid("Reward", {**reward, "recipients": []})
        self.assert_invalid("Reward", {**reward, "recipients": ["dispatch", "dispatch"]})
        self.assert_invalid("Reward", {**reward, "recipients": None})

    def test_validation_does_not_insert_optional_defaults(self) -> None:
        observation = deepcopy(PROJECTION)
        observation["sources"] = {"parameters": {"kind": "parameters"}}
        original = deepcopy(observation)
        self.assert_valid("Observation", observation)
        self.assertEqual(observation, original)


class DirectoryManifestSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(
            resources.files("optpilot.schemas")
            .joinpath("directory-manifest-v1.schema.json")
            .read_text(encoding="utf-8")
        )
        cls.validator = Draft202012Validator(cls.schema)

    def test_manifest_is_a_valid_schema_and_preserves_empty_directories(self) -> None:
        self.assertEqual(self.schema["$id"], "https://optpilot.io/schemas/directory-manifest-v1.schema.json")
        Draft202012Validator.check_schema(self.schema)
        self.validator.validate({"format": "optpilot.directory.v1", "entries": []})
        self.validator.validate({
            "format": "optpilot.directory.v1",
            "entries": [
                {"path": "empty", "kind": "directory"},
                {"path": "\u6570\u636e", "kind": "directory"},
                {"path": "\u6570\u636e/input.json", "kind": "file", "blob": "blob:sha256:" + "a" * 64, "executable": False},
                {"path": "run", "kind": "file", "blob": "blob:sha256:" + "0" * 64, "executable": True},
            ],
        })

    def test_manifest_rejects_wrong_entry_kinds_fields_and_content_identities(self) -> None:
        file_entry = {"path": "run", "kind": "file", "blob": "blob:sha256:" + "a" * 64, "executable": True}
        entries = [
            {"path": "link", "kind": "symlink", "target": "run"},
            {"path": "empty", "kind": "directory", "executable": False},
            {"path": "", "kind": "directory"},
            {"path": None, "kind": "directory"},
            {**file_entry, "blob": "directory:sha256:" + "a" * 64},
            {**file_entry, "blob": "blob:sha256:" + "A" * 64},
            {**file_entry, "blob": "blob:sha256:" + "a" * 63},
            {**file_entry, "blob": "blob:sha256:" + "a" * 64 + "\n"},
            {**file_entry, "executable": 1},
            {key: value for key, value in file_entry.items() if key != "blob"},
            {key: value for key, value in file_entry.items() if key != "executable"},
        ]
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertFalse(self.validator.is_valid({"format": "optpilot.directory.v1", "entries": [entry]}))
        for manifest in (
            {"format": "optpilot.directory.v2", "entries": []},
            {"format": "optpilot.directory.v1", "entries": {}, "extra": True},
            {"format": "optpilot.directory.v1"},
            {"entries": []},
        ):
            with self.subTest(manifest=manifest):
                self.assertFalse(self.validator.is_valid(manifest))


if __name__ == "__main__":
    unittest.main()
