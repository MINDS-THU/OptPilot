"""Validation of method-declared interfaces."""

from __future__ import annotations

import unittest

from optpilot.config import compile_interface_launch_profiles

class MethodInterfaceTest(unittest.TestCase):
    def test_method_interface_rejects_container_only_fields_kindly(self) -> None:
        bad = {
            "label": "x",
            "command": ["python", "app.py"],
            "presentation": {"kind": "web", "port": 0},
        }
        with self.assertRaises((TypeError, ValueError)):
            compile_interface_launch_profiles(bad, component_kind="method")

if __name__ == "__main__":
    unittest.main()
