"""Shipped examples must show meaningful names in the current experiment catalog."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GROUPS = ("environments", "tasks", "instances", "suites", "candidates", "generators", "studies")


def manifests():
    return sorted((ROOT / "catalog").glob("*/optpilot.experiment.yaml")) + [
        ROOT / "src/optpilot/_starter/document_search/optpilot.experiment.yaml"
    ]


class ShippedComponentNamesTest(unittest.TestCase):
    def test_every_shipped_component_declares_a_display_name(self):
        examples = manifests()
        self.assertGreater(len(examples), 1, "Check the public catalog as well as the installed starter")
        for path in examples:
            with self.subTest(manifest=str(path.relative_to(ROOT))):
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
                count = 0
                for group in GROUPS:
                    for component in document.get(group, []):
                        count += 1
                        field = "title" if group == "studies" else "name"
                        self.assertTrue(str(component.get(field) or "").strip(),
                                        f"{group}/{component['id']} needs a {field}")
                self.assertGreater(count, 0, "An empty discovery must not pass the naming check")

    def test_current_schema_accepts_the_named_examples(self):
        from optpilot.schema_validation import validate_experiment_schema

        for path in manifests():
            with self.subTest(manifest=str(path.relative_to(ROOT))):
                validate_experiment_schema(yaml.safe_load(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
