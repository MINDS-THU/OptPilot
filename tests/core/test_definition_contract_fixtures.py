"""Approved design payloads are executable inputs to the packaged contract."""

import hashlib
import json
from pathlib import Path
import unittest

from optpilot.definition_validation import DEFINITION_KINDS, validate_definition_document


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/definition-v1/material"


class DefinitionContractFixturesTest(unittest.TestCase):
    def test_material_payloads_are_preserved_and_all_kinds_validate(self):
        index = json.loads((FIXTURES / "index.json").read_text())
        source = ROOT / index["source"]
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), index["source_sha256"])
        approved = json.loads(source.read_text())
        kinds = set()
        for reference, filename in index["definitions"].items():
            with self.subTest(reference=reference):
                document = json.loads((FIXTURES / filename).read_text())
                self.assertEqual(document["spec"], approved["objects"][reference]["value"])
                self.assertEqual(document["kind"], approved["objects"][reference]["type"])
                kinds.add(document["kind"])
                result = validate_definition_document(document)
                self.assertTrue(result.valid, result.to_dict())
        self.assertEqual(kinds, set(DEFINITION_KINDS))
        runtime = json.loads((FIXTURES / index["runtime"]).read_text())
        self.assertEqual(runtime["spec"], approved["runtime"])
        self.assertNotIn(runtime["kind"], DEFINITION_KINDS)
        result = validate_definition_document(runtime)
        self.assertTrue(result.valid, result.to_dict())

    def test_environment_interface_remains_distinct_from_implementation(self):
        document = json.loads((FIXTURES / "material-lab-v1.json").read_text())
        document["kind"] = "EnvironmentInterface"
        result = validate_definition_document(document)
        self.assertFalse(result.valid)


if __name__ == "__main__":
    unittest.main()
