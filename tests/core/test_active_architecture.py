"""Active entry points stay independent of retained controllers and identity bytes stay stable."""

import ast
from pathlib import Path
import unittest

from optpilot import _content_identity as shared
from optpilot.realm import refs as retained

ROOT = Path(__file__).resolve().parents[2] / "src" / "optpilot"
ENTRY_POINTS = (
    "optpilot.cli", "optpilot.experiment", "optpilot.experiment_bundle", "optpilot.diagnostics",
    "optpilot.comparison_report", "optpilot._experiment_worker", "optpilot._ssh_trial_worker",
    "optpilot._harbor_supervisor",
)


def reachable_modules(root=ROOT):
    modules = {"optpilot." + ".".join(path.relative_to(root).with_suffix("").parts): path
               for path in root.rglob("*.py") if "__pycache__" not in path.parts}
    pending, seen = list(ENTRY_POINTS), set()
    while pending:
        name = pending.pop()
        if name in seen or name not in modules:
            continue
        seen.add(name)
        tree = ast.parse(modules[name].read_text(encoding="utf-8"))
        package = name.rsplit(".", 1)[0]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
                base = ".".join([*prefix, *([node.module] if node.module else [])])
                candidates = [base, *(base + "." + alias.name for alias in node.names)]
                if not node.level and node.module and node.module.startswith("_"):
                    candidates.append("optpilot." + node.module)  # Uploaded standalone workers.
            else:
                continue
            for candidate in candidates:
                if candidate in modules:
                    pending.append(candidate)
                elif candidate + ".__init__" in modules:
                    pending.append(candidate + ".__init__")
    return seen


class ActiveArchitectureTest(unittest.TestCase):
    def test_retired_cli_is_absent_from_runtime_source(self):
        self.assertFalse((ROOT / "_retired_cli.py").exists())

    def test_active_entry_points_do_not_reach_retained_controllers(self):
        reached = reachable_modules()
        self.assertGreater(len(reached), 20, "The import inventory must not pass without traversing the runtime")
        self.assertIn("optpilot._content_identity", reached)
        self.assertIn("optpilot._runtime_receipt", reached)
        forbidden = [name for name in reached if name.startswith("optpilot.realm.")
                     or name == "optpilot._retired_cli" or ".retained_" in name]
        self.assertEqual(forbidden, [], "Active runtime must not acquire a retained-runtime dependency")

    def test_shared_identity_matches_vectors_from_the_previous_release(self):
        # Captured from unchanged public commit353c5e5, before extraction.
        value = {"中文": "é", "z": [True, None, 1.5]}
        self.assertEqual(shared.canonical_json_bytes(value), '{"z":[true,null,1.5],"中文":"é"}'.encode())
        self.assertEqual(shared.request_digest(value), "019f16f47c0ca8cf9f2562318809949e497298093dab7105552d6ad1ce0ab7bd")
        self.assertEqual(str(shared.BlobRef.from_bytes(b"OptPilot frozen input\x00\xff")),
                         "blob:sha256:e2d3221b73cad2ce1a115f657e01b9f9cd97e4765f6f8ca7af81b5cbf1a67973")
        self.assertIs(retained.BlobRef, shared.BlobRef)
        self.assertIs(retained.request_digest, shared.request_digest)
        self.assertIs(retained.canonical_json_bytes, shared.canonical_json_bytes)


if __name__ == "__main__":
    unittest.main()
