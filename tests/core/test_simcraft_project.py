"""Routed policy and trusted SimCraft import checks. The SDK remains optional."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from jsonschema.exceptions import ValidationError

from optpilot import simcraft
from test_simcraft_runner import boundary, queue

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "catalog" / "simcraft_dispatch" / "simulation"
SDK = os.environ.get("OPTPILOT_TEST_SIMCRAFT_PYTHON")


def routed():
    first = boundary(0, "request-one")
    first.request.context = {"operation": "choose", "private": "never expose to the policy"}
    second = boundary(1, "request-two")
    second.request.context = {"operation": "delay"}
    second.request.observation = 9
    model = queue(first, second, boundary(2))
    model.BINDING.pop("operation")
    model.BINDING.update(operations=["choose", "delay"], event_sources={"done": "line.tick", "idle": "line.idle"})
    model.INTERFACE["operations"]["delay"] = {
        "call_mode": "on_request", "request_data_schema": {"type": "integer"},
        "arguments_schema": {"type": "boolean"}, "result_schema": {"type": "boolean"},
    }
    model.INTERFACE["events"]["idle"] = {"schema": {"type": "boolean"}}
    model.finish.return_value = {"events": [{"event": "idle", "data": False}, {"event": "done", "data": {"count": 1}}]}
    return model, first, second


class RoutedContractTests(unittest.TestCase):
    def test_route_each_public_observation_to_its_operation(self):
        model, _, _ = routed()
        policies = {"choose": Mock(return_value={"capacity": 2}), "delay": Mock(return_value=False)}
        result = simcraft.run(model, {"depth": 1}, policies)
        policies["choose"].assert_called_once_with({"depth": 2})
        policies["delay"].assert_called_once_with(9)
        self.assertEqual([r["operation"] for r in result["decisions"]], ["choose", "delay"])
        self.assertEqual([r["action"] for r in result["decisions"]], [{"capacity": 2}, False])
        self.assertEqual(result["events"], model.finish.return_value["events"])
        model.build.return_value.close.assert_called_once()

    def test_binding_and_policy_mismatch_fail_before_start(self):
        for changes in ({"operations": ["choose", "choose"]}, {"operations": ["choose"]}, {"operation": "delay"},
                        {"event_sources": {"done": "x.y", "idle": "x.y"}}, {"event_sources": {"done": "x.y"}},
                        {"event_sources": {"done": ".y", "idle": "x.y"}}):
            with self.subTest(changes=changes):
                model, _, _ = routed()
                model.BINDING.update(changes)
                with self.assertRaises(ValueError):
                    simcraft.describe(model)
                model.build.assert_not_called()
        for policies in (lambda obs: True, {"choose": Mock()}, {"choose": Mock(), "delay": False},
                         {"choose": Mock(), "delay": Mock(), "extra": Mock()}):
            model, _, _ = routed()
            with self.assertRaisesRegex(ValueError, "one policy"):
                simcraft.run(model, {"depth": 1}, policies)
            model.build.assert_not_called()

    def test_unknown_route_rejects_before_calling_any_policy(self):
        for context in (None, {}, {"operation": "missing"}, {"operation": []}):
            model, first, _ = routed()
            first.request.context = context
            choose = Mock()
            with self.assertRaisesRegex(ValueError, "operation"):
                simcraft.run(model, {"depth": 1}, {"choose": choose, "delay": choose})
            choose.assert_not_called()
            model.build.return_value.respond.assert_not_called()
            model.build.return_value.close.assert_called_once()

    def test_each_route_has_its_own_action_and_event_validation(self):
        policies = {"choose": lambda obs: {"capacity": 1}, "delay": lambda obs: 1}
        model, _, _ = routed()
        with self.assertRaises(ValidationError):
            simcraft.run(model, {"depth": 1}, policies)
        model.build.return_value.respond.assert_called_once_with("request-one", {"capacity": 1})
        for event, error in (({"event": "unknown", "data": 1}, ValueError),
                             ({"event": "idle", "data": 2}, ValidationError), (False, ValueError)):
            model, _, _ = routed()
            model.finish.return_value["events"] = [event]
            with self.assertRaises(error):
                simcraft.run(model, {"depth": 1}, {**policies, "delay": lambda obs: False})


@unittest.skipUnless(SDK, "Set OPTPILOT_TEST_SIMCRAFT_PYTHON to an interpreter with the SDK and Core dependencies.")
class ProjectTests(unittest.TestCase):
    def test_real_projects(self):
        subprocess.run([SDK, str(Path(__file__).resolve()), "_sdk"], timeout=90, check=True, cwd=ROOT,
                       env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"})

    @unittest.skipUnless(os.name == "posix", "The Callback host requires POSIX.")
    def test_two_connections_restore_and_switch_control_on_the_real_host(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
        demo = subprocess.check_output([SDK, "-m", "catalog.simcraft_dispatch.run"], cwd=ROOT, env=env, timeout=60)
        native = subprocess.check_output([SDK, "-I", str(EXAMPLE / "model.py")], cwd=ROOT, env=env, timeout=30)
        result = json.loads(demo)
        self.assertEqual(result["connections"], 2)
        self.assertEqual(result["event_times"], [10, 60, 70, 120])
        self.assertEqual(result["events"], json.loads(native)["events"])
        self.assertEqual(result["stale_reply"], "reply_permission_revoked")
        self.assertEqual(result["restored_pending_at"], 60)
        self.assertEqual([x["connection"] for x in result["actions"]], ["scheduler", "staffing"] * 2)


class _RealProjectChecks(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = shutil.copytree(EXAMPLE, self.root / "simulation")
        self.store = self.root / "store"

    def append(self, text):
        with (self.project / "model.py").open("a", encoding="utf-8") as stream:
            stream.write("\n" + text + "\n")

    def check_standalone_and_external_agree_but_a_policy_can_change_results(self):
        path = sys.path[:]
        old = sys.modules.get("model")
        with simcraft.load_project(self.project) as model:
            native = model.build()
            try:
                native.advance(120)
                snapshot = model.finish(native)
            finally:
                native.close()
            answer = simcraft.run(model, model.INITIAL, model.POLICIES)
            self.assertEqual(snapshot, {k: answer[k] for k in snapshot})
            slower = simcraft.run(model, model.INITIAL, {**model.POLICIES, "assign_packers": lambda obs: 1})
            self.assertEqual((answer["metrics"]["remaining"], slower["metrics"]["remaining"]), (3, 5))
        self.assertEqual(path, sys.path)
        self.assertIs(sys.modules.get("model"), old)
        self.append('INITIAL["express"] = 17')
        with simcraft.load_project(self.project) as other:
            self.assertEqual(other.INITIAL["express"], 17)

    def check_only_approved_files_enter_the_frozen_program(self):
        from optpilot.definition_resources import read_directory

        (self.project / "rates.json").write_text('{"count": 8}')
        (self.project / "unrelated.txt").write_text("unrelated")
        self.append("""from pathlib import Path
INITIAL["regular"] = json.loads(Path(__file__).with_name("rates.json").read_text())["count"]
Path(__file__).with_name("generated.log").write_text("build log")""")
        with self.assertRaises(FileNotFoundError):
            simcraft.register_project(self.project, self.store)
        registered = simcraft.register_project(self.project, self.store, files=["rates.json"])
        resolution = registered["resolution"]
        entries = read_directory(self.store, resolution["program"]["source"])["entries"]
        self.assertEqual({item["path"] for item in entries if item["kind"] == "file"},
                         {"provider.py", "binding.json", "project/model.py", "project/workbench.json", "project/rates.json"})
        self.assertEqual(len(resolution["configuration"]["simcraft"]["sha256"]), 64)
        # A subsequent change yields a new Environment version, never a rewrite.
        (self.project / "rates.json").write_text('{"count": 12}')
        changed = simcraft.register_project(self.project, self.store, files=["rates.json"])
        self.assertNotEqual(registered["environment"], changed["environment"])
        self.assertEqual(registered["interface"], changed["interface"])

    def check_file_boundaries_and_invalid_entrypoints(self):
        extra = self.root / "extra.py"
        extra.write_text("raise AssertionError()")
        cases = [str(extra), "../extra.py", ".hidden", "."]
        if os.name == "posix":
            (self.project / "link.py").symlink_to(extra)
            cases.append("link.py")
        for item in cases:
            with self.subTest(item=item), self.assertRaises(ValueError):
                simcraft.register_project(self.project, self.store, files=[item])
        for name in ("../extra:build", "model:finish", "sys:build", "absent:build"):
            (self.project / "workbench.json").write_text(json.dumps({"entrypoint": name}))
            with self.subTest(name=name), self.assertRaises(ValueError), simcraft.load_project(self.project):
                self.fail("Loaded an invalid project")

    def check_playback_view_is_frozen_from_a_project_relative_html_file(self):
        from optpilot.definition_resources import read_directory

        manifest = self.project / "workbench.json"
        config = json.loads(manifest.read_text())
        (self.project / "viewer.html").write_text("<title>Playback</title>")
        (self.root / "outside.html").write_text("<title>Outside the project</title>")
        for value in ([], "model.py", "missing.html", "../outside.html", str(self.root / "outside.html")):
            with self.subTest(playback_view=value), self.assertRaises(ValueError):
                manifest.write_text(json.dumps({**config, "playback_view": value}))
                simcraft.register_project(self.project, self.store)
        manifest.write_text(json.dumps({**config, "playback_view": "viewer.html"}))
        registration = simcraft.register_project(self.project, self.store)
        frozen = read_directory(self.store, registration["resolution"]["program"]["source"])
        self.assertIn("project/viewer.html", {entry["path"] for entry in frozen["entries"] if entry["kind"] == "file"})

    def check_declaration_validation_before_registration(self):
        self.append('BINDING["event_sources"]["packed"] = "cell.missing"')
        with self.assertRaisesRegex(ValueError, "event output"):
            simcraft.register_project(self.project, self.store)
        self.append('INITIAL_SCHEMA["properties"]["unselected"] = {"$ref": "missing.json"}')
        with self.assertRaises(ValueError), simcraft.load_project(self.project):
            self.fail("Accepted a schema with an unavailable external dependency")

    def check_callback_rollback_and_replay_divergence(self):
        from optpilot._simcraft_callback import SimCraftCallback

        with simcraft.load_project(self.project) as model:
            provider = SimCraftCallback(model)
            self.addCleanup(provider.close)
            outputs = []
            original = provider.initialize(model.INITIAL, outputs.append)
            self.assertEqual(len(outputs), 1)
            pending = original["pending"]

            def submit(state, value):
                call = {**pending, "arguments": value, "call_id": "one"}
                provider.submit(state, call, {"data": pending["data"]}, outputs.append)

            with self.assertRaises(ValueError):
                submit(deepcopy(original), 1)
            with self.assertRaisesRegex(ValueError, "pending"):
                provider.advance_exact(original, 2, outputs.append)
            submit(deepcopy(original), "express")  # Simulate a rolled-back Callback transaction.
            state = deepcopy(original)
            submit(state, "regular")
            provider.advance_exact(state, 5, outputs.append)
            self.assertEqual(state["clock"], 5)
            self.assertEqual(len(outputs), 1)
            provider.close()
            provider.advance_exact(state, 100, outputs.append)
            self.assertEqual(state["clock"], 10)
            self.assertEqual([row["type"] for row in outputs], ["operation_requested", "event", "operation_requested"])
            self.assertEqual(outputs[1]["data"], {"lane": "regular", "waiting": 4})
            saved = deepcopy(state)
            saved["steps"][1]["reply"] = "express"
            with self.assertRaisesRegex(RuntimeError, "diverged"):
                provider.submit(saved, {**saved["pending"], "call_id": "next", "arguments": 2},
                                {"data": saved["pending"]["data"]}, outputs.append)
            self.assertEqual(len(outputs), 3)


if __name__ == "__main__" and sys.argv[1:] == ["_sdk"]:
    checks = unittest.TestSuite(_RealProjectChecks(name) for name in dir(_RealProjectChecks) if name.startswith("check_"))
    sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(checks).wasSuccessful() else 1)
