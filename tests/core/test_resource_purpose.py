from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from optpilot.config import validate_authoring_config



class ResourcePurposeTest(unittest.TestCase):
    def _write_manifest(self, root: Path, **updates: object) -> Path:
        resource = root / "resources" / "example"
        resource.mkdir(parents=True)
        manifest = {
            "apiVersion": "optpilot.io/v1",
            "config": "resource",
            "id": "example",
            "name": "Example Resource",
            **updates,
        }
        path = resource / "optpilot.resource.yaml"
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        return path

    def test_schema_accepts_only_the_four_declared_resource_purposes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for purpose in ("generator", "viewer", "template", "reference"):
                with self.subTest(purpose=purpose):
                    path = self._write_manifest(root / purpose, purpose=purpose)
                    self.assertTrue(validate_authoring_config(path)["valid"])

            invalid = self._write_manifest(root / "invalid", purpose="dashboard")
            result = validate_authoring_config(invalid)
            self.assertFalse(result["valid"])
            self.assertIn("purpose", " ".join(result["errors"]))

if __name__ == "__main__":
    unittest.main()
