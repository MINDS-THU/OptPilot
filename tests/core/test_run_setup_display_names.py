"""Keep display titles on the versioned studies shipped in the catalog."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CATALOG = _ROOT / "catalog"


def _shipped_studies() -> list[tuple[Path, dict]]:
    studies = []
    for path in sorted(_CATALOG.glob("*/optpilot.experiment.yaml")):
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        studies.extend((path, study) for study in manifest.get("studies", []))
    return studies


class RunSetupNamesTest(unittest.TestCase):
    def test_the_schemas_allow_a_display_title(self) -> None:
        schemas_dir = _ROOT / "src/optpilot/schemas"
        legacy_schema = json.loads((schemas_dir / "study.schema.json").read_text(encoding="utf-8"))
        experiment_schema = json.loads((schemas_dir / "experiment.schema.json").read_text(encoding="utf-8"))
        versioned_schema = experiment_schema["$defs"]["study"]
        for schema in (legacy_schema, versioned_schema):
            self.assertIn("title", schema["properties"])
            self.assertNotIn("title", schema.get("required", []))

    def test_there_are_shipped_run_setups_to_check(self) -> None:
        self.assertEqual(
            {study["id"] for _, study in _shipped_studies()},
            {"compare-normal", "compare-stress", "compare-workflows", "tune"},
        )

    def test_every_shipped_run_setup_has_a_distinct_title(self) -> None:
        for path, study in _shipped_studies():
            with self.subTest(path=path.relative_to(_ROOT), study=study["id"]):
                title = study.get("title", "").strip()
                self.assertTrue(title)
                self.assertNotEqual(title, study["id"])


if __name__ == "__main__":
    unittest.main()
