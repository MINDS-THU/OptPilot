"""Public format dispatch and declaration validation, without runtime claims."""

from __future__ import annotations

import copy
import datetime
import json
import unittest
from unittest.mock import patch

from optpilot.definition_validation import (
    DEFINITION_KINDS,
    DEFINITION_SCHEMA,
    DOCUMENT_KINDS,
    definition_capabilities,
    detect_document_format,
    require_definition_document,
    validate_definition_document,
)
from optpilot.schema_validation import ValidationResult, validate_experiment_schema


def interface_document(schema=True):
    return {
        "$schema": DEFINITION_SCHEMA,
        "kind": "EnvironmentInterface",
        "spec": {
            "operations": {
                "measure": {
                    "arguments_schema": schema,
                    "result_schema": {"type": "number"},
                    "call_mode": "proactive",
                }
            },
            "events": {},
        },
    }


class DefinitionFormatTest(unittest.TestCase):
    def test_capabilities_report_only_implemented_support_and_return_fresh_data(self):
        expected = {
            "format": "optpilot.contract-capabilities.v1",
            "definition_schema": DEFINITION_SCHEMA,
            "definition_kinds": list(DEFINITION_KINDS),
            "configuration_kinds": ["RuntimeSettings"],
            "capabilities": [
                "definition.validate", "definition.validate_links", "definition.save", "definition.create", "definition.read", "definition.page",
                "definition.relations.page", "definition.graph.page",
                "resource.freeze", "resource.read", "resource.materialize",
                "definition.bundle.export", "definition.bundle.inspect", "definition.bundle.import",
                "definition.convert_candidate.preview", "definition.convert_candidate.apply",
                "runtime_settings.validate", "evaluation.preflight", "evaluation.page", "evaluation.report",
                "evaluation.requests",
                "evaluation.activity.page", "evaluation.activity.detail", "evaluation.activity.measurement.page",
                "evaluation.search.overview", "evaluation.search.page", "evaluation.search.detail",
                "evaluation.shared.page", "evaluation.shared.preflight",
                "evaluation.local", "evaluation.local.shared",
            ],
        }
        first = definition_capabilities()
        self.assertEqual(json.loads(json.dumps(first)), expected)
        first["definition_kinds"].clear()
        first["configuration_kinds"].append("Other")
        first["capabilities"].append("definition.execute")
        self.assertEqual(definition_capabilities(), expected)

    def test_supported_marker_selects_new_format_before_content_validation(self):
        document = {"$schema": DEFINITION_SCHEMA}
        self.assertEqual(detect_document_format(document), "definition-v1")
        self.assertFalse(validate_definition_document(document).valid)

    def test_legacy_dispatch_preserves_free_string_api_version(self):
        for document in ({}, {"apiVersion": "historical-free-string", "kind": "Experiment"}):
            with self.subTest(document=document):
                validate_experiment_schema(document)
                self.assertEqual(detect_document_format(document), "experiment-legacy")
                self.assertFalse(validate_definition_document(document).valid)

    def test_unknown_or_malformed_markers_never_fall_back_to_legacy(self):
        for marker in (None, "", [], {}, 1, "https://optpilot.io/schemas/definition-v2.schema.json"):
            with self.subTest(marker=marker):
                document = {"$schema": marker, "apiVersion": "historical-free-string"}
                with self.assertRaisesRegex(ValueError, "unsupported schema marker"):
                    detect_document_format(document)
                self.assertFalse(validate_definition_document(document).valid)

    def test_unmarked_new_document_is_not_guessed_as_legacy(self):
        document = interface_document()
        del document["$schema"]
        with self.assertRaisesRegex(ValueError, "Additional properties"):
            detect_document_format(document)
        self.assertEqual(validate_definition_document(document).errors[0].path, "$.$schema")

    def test_invalid_legacy_document_fails_schema_validation(self):
        for document in ({"tasks": [{"id": "missing-contract"}]}, {"apiVersion": 1}):
            with self.subTest(document=document), self.assertRaises(ValueError):
                detect_document_format(document)

    def test_runtime_settings_is_validation_only(self):
        self.assertEqual(len(DEFINITION_KINDS), 8)
        self.assertNotIn("RuntimeSettings", DEFINITION_KINDS)
        self.assertIn("RuntimeSettings", DOCUMENT_KINDS)
        result = validate_definition_document({
            "$schema": DEFINITION_SCHEMA,
            "kind": "RuntimeSettings",
            "spec": {"backends": {}, "participants": {}},
        })
        self.assertTrue(result.valid, result.to_dict())


class DefinitionValidationTest(unittest.TestCase):
    def test_valid_result_uses_existing_public_result_type_and_does_not_mutate(self):
        document = interface_document()
        original = copy.deepcopy(document)
        result = validate_definition_document(document)
        self.assertIsInstance(result, ValidationResult)
        self.assertEqual(result.to_dict(), {"valid": True, "errors": []})
        self.assertIsNone(require_definition_document(document))
        self.assertEqual(document, original)

    def test_kind_is_required_exact_and_known(self):
        for kind in (None, "task", "Unknown", [], 1):
            with self.subTest(kind=kind):
                document = interface_document()
                document["kind"] = kind
                result = validate_definition_document(document)
                self.assertFalse(result.valid)
                self.assertTrue(any(issue.path == "$.kind" for issue in result.errors))
        document = interface_document()
        del document["kind"]
        self.assertFalse(validate_definition_document(document).valid)

    def test_invalid_field_has_precise_path_and_require_has_file_context(self):
        document = interface_document({"type": "not-a-json-schema-type"})
        result = validate_definition_document(document)
        self.assertFalse(result.valid)
        self.assertTrue(any(issue.path.endswith("arguments_schema.type") for issue in result.errors))
        with self.assertRaisesRegex(ValueError, r"interface\.json failed schema validation:.*arguments_schema"):
            require_definition_document(document, config_path="interface.json")

    def test_rejects_non_json_and_non_finite_values_before_jsonschema(self):
        for value in (float("nan"), float("inf"), -float("inf"), (1, 2), b"bytes", {1, 2},
                      datetime.date(2026, 12, 8), {1: "non-string-key"}):
            with self.subTest(value=value):
                document = interface_document()
                document["spec"]["extra"] = value
                with patch("optpilot.definition_validation._validator") as validator:
                    self.assertFalse(validate_definition_document(document).valid)
                    with self.assertRaises(ValueError):
                        detect_document_format(document)
                    validator.assert_not_called()

    def test_rejects_cycles_but_allows_shared_json_values(self):
        document = interface_document()
        document["spec"]["loop"] = document
        self.assertIn("cyclic", validate_definition_document(document).errors[0].message)
        schema = {"type": "number"}
        document = interface_document(schema)
        document["spec"]["operations"]["measure"]["result_schema"] = schema
        self.assertTrue(validate_definition_document(document).valid)

    def test_document_must_be_object(self):
        for document in (None, False, [], "document", 1):
            with self.subTest(document=document):
                self.assertFalse(validate_definition_document(document).valid)
                with self.assertRaises(ValueError):
                    detect_document_format(document)

    def test_business_values_with_schema_like_keys_are_not_interpreted(self):
        document = {
            "$schema": DEFINITION_SCHEMA,
            "kind": "Candidate",
            "spec": {"implementations": [{"task": "unresolved-task/v1", "bindings": {
                "recipe": {"kind": "value", "decision": "recipe",
                           "value": {"schema": {"type": "wrong"}, "options_schema": {"type": 7}},
                           "invoke": {"when": "on_start", "operation": "unresolved-operation"}},
            }}]},
        }
        result = validate_definition_document(document)
        self.assertTrue(result.valid, result.to_dict())

    def test_structure_validation_does_not_require_reference_availability(self):
        document = {"$schema": DEFINITION_SCHEMA, "kind": "TaskSuite",
                    "spec": {"name": "suite", "instances": ["not-registered/v1"]}}
        self.assertTrue(validate_definition_document(document).valid)


class EmbeddedJSONSchemaTest(unittest.TestCase):
    def assert_schema_valid(self, schema):
        result = validate_definition_document(interface_document(schema))
        self.assertTrue(result.valid, result.to_dict())

    def test_boolean_schemas_and_data_annotations_are_accepted(self):
        for schema in (True, False, {}, {"$schema": "https://json-schema.org/draft/2020-12/schema#"},
                       {"type": "object", "default": {"$ref": "#missing"},
                                      "examples": [{"$schema": "business-value", "type": "wrong"}],
                                      "const": {"options_schema": {"type": "wrong"}}}):
            with self.subTest(schema=schema):
                self.assert_schema_valid(schema)

    def test_nested_metaschema_errors_are_rejected(self):
        for schema in ({"properties": {"x": {"type": "wrong"}}}, {"required": "x"},
                       {"type": "number", "minimum": "zero"}, {"pattern": "["},
                       {"$ref": "#/default", "default": {"type": "wrong"}}):
            with self.subTest(schema=schema):
                self.assertFalse(validate_definition_document(interface_document(schema)).valid)

    def test_local_references_and_anchors_are_checked(self):
        self.assert_schema_valid({"$defs": {"value": {"type": "integer"}}, "$ref": "#/$defs/value"})
        self.assert_schema_valid({"$defs": {"value": {"$anchor": "value", "type": "integer"}}, "$ref": "#value"})
        for schema in ({"$ref": "#/$defs/missing"}, {"$ref": "#missing"}, {"$dynamicRef": "#missing"}):
            with self.subTest(schema=schema):
                result = validate_definition_document(interface_document(schema))
                self.assertFalse(result.valid)
                self.assertIn("cannot be resolved", result.errors[0].message)

    def test_recursive_local_and_multiple_resource_references_terminate(self):
        self.assert_schema_valid({"$ref": "#"})
        self.assert_schema_valid({
            "$id": "https://schemas.example/root",
            "$defs": {"a": {"$id": "a", "$ref": "b"}, "b": {"$id": "b", "$ref": "a"}},
            "$ref": "a",
        })
        self.assert_schema_valid({"$dynamicAnchor": "node", "properties": {"next": {"$dynamicRef": "#node"}}})

    def test_external_references_are_deferred_without_network_retrieval(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("network access")), \
             patch("socket.create_connection", side_effect=AssertionError("network access")), \
             patch("optpilot.definition_validation._deny_retrieval", side_effect=AssertionError("retrieval")):
            self.assert_schema_valid({"$ref": "https://schemas.example/external.json#/$defs/value"})
            self.assert_schema_valid({"$ref": "external.json"})

    def test_unknown_or_older_dialects_are_rejected_at_schema_locations_only(self):
        for schema in ({"$schema": "https://unknown.example/schema"},
                       {"$schema": "http://json-schema.org/draft-07/schema#"},
                       {"$defs": {"nested": {"$schema": "https://unknown.example/schema"}}}):
            with self.subTest(schema=schema):
                self.assertFalse(validate_definition_document(interface_document(schema)).valid)

    def test_malformed_uri_references_return_errors_instead_of_crashing(self):
        for schema in ({"$id": "http://[bad"}, {"$ref": "http://[bad"},
                       {"$id": "https://example.test", "properties": {"x": {"$id": "http://[bad"}}},
                       {"$ref": "has a space"}, {"$id": "bad%escape"}):
            with self.subTest(schema=schema):
                result = validate_definition_document(interface_document(schema))
                self.assertFalse(result.valid)
                self.assertTrue(any("URI" in issue.message or "uri" in issue.message for issue in result.errors))


if __name__ == "__main__":
    unittest.main()
