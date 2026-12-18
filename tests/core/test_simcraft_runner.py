"""Contract checks for the in-process SimCraft bridge. The SDK is optional."""

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from jsonschema.exceptions import SchemaError, ValidationError
from referencing.exceptions import Unresolvable

from optpilot import simcraft


def record(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def boundary(at, request_id=None, *, gateway="dispatcher", status=None):
    request = None
    if request_id is not None:
        request = SimpleNamespace(component_id=gateway, request_id=request_id,
                                  observation={"depth": 2}, context={"internal": True})
    return SimpleNamespace(time=at, request=request, status=status or ("decision" if request else "reached"))


def queue(*boundaries):
    """A deterministic protocol double with no SimCraft, service or file imports."""
    count = {"type": "integer", "minimum": 0}
    capacity = record(capacity={"type": "integer", "enum": [1, 2]})
    operation = dict(call_mode="on_request", request_data_schema=record(depth=count),
                     arguments_schema=capacity, result_schema=capacity)
    runtime = SimpleNamespace(advance=Mock(side_effect=boundaries or [boundary(0, "r"), boundary(2)]),
                              respond=Mock(), close=Mock())
    return SimpleNamespace(
        INTERFACE={"operations": {"choose": operation}, "events": {"done": {"schema": record(count=count)}}},
        INITIAL_SCHEMA={"$defs": {"start": record(depth=count)}, "$ref": "#/$defs/start"},
        BINDING={"entrypoint": "build", "operation": "choose", "unit": "s", "gateway": "dispatcher", "horizon": 2},
        build=Mock(return_value=runtime),
        finish=Mock(return_value={"events": [{"count": 1}], "metrics": {"completed": 1}}),
    )


def choose(observation):
    return {"capacity": 1}


class SimCraftRunnerTest(unittest.TestCase):
    def test_describe_is_detached_and_does_not_start_a_world(self):
        model = queue()
        contract = simcraft.describe(model)
        self.assertEqual(contract["interface"], {
            "$schema": simcraft.SCHEMA, "kind": "EnvironmentInterface", "spec": model.INTERFACE,
        })
        self.assertEqual(contract["binding"], model.BINDING)
        contract["interface"]["spec"].clear()
        contract["binding"]["unit"] = "min"
        self.assertIn("operations", model.INTERFACE)
        self.assertEqual(model.BINDING["unit"], "s")
        model.build.assert_not_called()

    def test_only_public_copies_cross_the_policy_boundary(self):
        first = boundary(0, "first")
        model = queue(first, boundary(0, "second"), boundary(2))
        runtime = model.build.return_value
        initial = {"depth": 2}

        def decide(observation):
            self.assertEqual(observation, {"depth": 2})
            observation.clear()
            return {"capacity": 2}

        runtime.respond.side_effect = lambda request_id, action: action.clear()
        runtime.close.side_effect = lambda: model.finish.return_value["events"].clear()
        result = simcraft.run(model, initial, decide, limit=2)
        model.build.assert_called_once_with(initial, external=True)
        self.assertIsNot(model.build.call_args.args[0], initial)
        self.assertEqual(runtime.advance.call_args_list, [call(2)] * 3)
        self.assertEqual([args.args[0] for args in runtime.respond.call_args_list], ["first", "second"])
        self.assertEqual(first.request.observation, initial)
        self.assertEqual(result["events"], [{"count": 1}])
        self.assertEqual(result["operation"], "choose")
        digest = sha256(b'{"depth":2}').hexdigest()
        self.assertEqual(result["decisions"], [
            {"at": 0, "action": {"capacity": 2}, "observation_sha256": digest},
        ] * 2)
        self.assertEqual(result["contract_sha256"], simcraft.run(queue(), initial, choose)["contract_sha256"])
        runtime.close.assert_called_once_with()

    def test_observation_only_model_never_needs_an_invented_policy(self):
        model = queue(boundary(2))
        model.INTERFACE["operations"] = {}
        model.BINDING = {"entrypoint": "build", "unit": "s", "horizon": 2, "operations": []}
        model.finish.return_value = {"events": [{"event": "done", "data": {"count": 1}}]}
        result = simcraft.run(model, {"depth": 2}, {})
        self.assertEqual(result["decisions"], [])
        self.assertEqual(result["events"], model.finish.return_value["events"])
        model.build.return_value.advance.side_effect = [boundary(1, "rogue")]
        with self.assertRaisesRegex(ValueError, "Unexpected decision gateway"):
            simcraft.run(model, {"depth": 2}, {})
        model.BINDING["gateway"] = "rogue"
        with self.assertRaisesRegex(ValueError, "no gateway"):
            simcraft.describe(model)

    def test_incompatible_bindings_are_rejected_before_build(self):
        for changes in ({"unit": "min"}, {"entrypoint": "other"}, {"operation": "missing"},
                        {"gateway": ""}, {"gateway": True}, {"horizon": 0}, {"horizon": True},
                        {"horizon": math.inf}, {"horizon": math.nan}):
            with self.subTest(changes=changes):
                model = queue()
                model.BINDING.update(changes)
                with self.assertRaises(ValueError):
                    simcraft.run(model, {"depth": 2}, choose)
                model.build.assert_not_called()
        model = queue()
        model.INTERFACE["events"]["extra"] = {"schema": {}}
        with self.assertRaisesRegex(ValueError, "single public"):
            simcraft.describe(model)
        model = queue()
        model.INTERFACE["operations"]["choose"]["call_mode"] = "proactive"
        with self.assertRaisesRegex(ValueError, "on_request"):
            simcraft.describe(model)

    def test_initial_schema_and_values_are_checked_before_build(self):
        model = queue()
        for initial in ({"depth": -1}, {"depth": True}, {"depth": 1, "extra": 0}, {}):
            with self.subTest(initial=initial), self.assertRaises(ValidationError):
                simcraft.run(model, initial, choose)
        model.INITIAL_SCHEMA = {"type": "unsupported"}
        with self.assertRaises(SchemaError):
            simcraft.describe(model)
        model.build.assert_not_called()

    def test_external_schema_references_are_never_fetched(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("network retrieval")) as urlopen, \
             patch("socket.create_connection", side_effect=AssertionError("network connection")) as connect:
            for ref in ("https://example.invalid/depth.json", "depth.json"):
                with self.subTest(ref=ref):
                    model = queue()
                    model.INITIAL_SCHEMA = record(depth={"$ref": ref})
                    with self.assertRaises(Unresolvable):
                        simcraft.run(model, {"depth": 2}, choose)
                    model.build.assert_not_called()
                    model = queue()
                    operation = model.INTERFACE["operations"]["choose"]
                    operation["request_data_schema"] = record(depth={"$ref": ref})
                    with self.assertRaises(Unresolvable):
                        simcraft.run(model, {"depth": 2}, choose)
                    model.build.return_value.close.assert_called_once_with()
            urlopen.assert_not_called()
            connect.assert_not_called()

    def test_bad_observation_does_not_reach_the_policy(self):
        first = boundary(0, "r")
        first.request.observation["private"] = True
        policy = Mock()
        model = queue(first)
        with self.assertRaises(ValidationError):
            simcraft.run(model, {"depth": 2}, policy)
        policy.assert_not_called()
        model.build.return_value.close.assert_called_once_with()

    def test_both_action_and_immediate_result_must_validate_before_commit(self):
        for field in ("arguments_schema", "result_schema"):
            with self.subTest(field=field):
                model = queue()
                model.INTERFACE["operations"]["choose"][field] = record(capacity={"const": 2})
                with self.assertRaises(ValidationError):
                    simcraft.run(model, {"depth": 2}, choose)
                model.build.return_value.respond.assert_not_called()
                model.build.return_value.close.assert_called_once_with()

    def test_finish_must_emit_finite_json_and_declared_events(self):
        for payload, error in (({"events": [{}]}, ValidationError), ({"events": {}}, ValueError),
                               ({"events": [], "metrics": {"score": math.inf}}, ValueError)):
            with self.subTest(payload=payload):
                model = queue()
                model.finish.return_value = payload
                with self.assertRaises(error):
                    simcraft.run(model, {"depth": 2}, choose)
                model.build.return_value.close.assert_called_once_with()

    def test_clock_gateway_and_final_status(self):
        for cut, error in ((boundary(-1), ValueError), (boundary(3), ValueError), (boundary(True), ValueError),
                           (boundary(math.nan), ValueError), (boundary(1, "r", gateway="other"), ValueError),
                           (boundary(1), RuntimeError), (boundary(2, status="stopped"), RuntimeError),
                           (boundary(2, status="pending"), RuntimeError),
                           (boundary(1, "r", status="reached"), RuntimeError)):
            with self.subTest(cut=cut):
                model = queue(cut)
                with self.assertRaises(error):
                    simcraft.run(model, {"depth": 2}, choose)
                model.finish.assert_not_called()
                model.build.return_value.close.assert_called_once_with()
        with self.assertRaisesRegex(ValueError, "clock"):
            simcraft.run(queue(boundary(1, "r"), boundary(0, "s")), {"depth": 2}, choose)

    def test_invalid_budgets_are_rejected(self):
        model = queue()
        for args in ({"limit": 0}, {"limit": True}, {"limit": 1.5}, {"timeout": True},
                     {"timeout": 0}, {"timeout": math.nan}, {"timeout": math.inf}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                simcraft.run(model, {"depth": 2}, choose, **args)
        model.build.assert_not_called()

    def test_exact_deadline_rejects_a_late_response_and_closes(self):
        model = queue()
        with patch.object(simcraft, "time") as clock:
            clock.monotonic.return_value = 4

            def slow_policy(obs):
                clock.monotonic.return_value = 5
                return choose(obs)

            with self.assertRaises(TimeoutError):
                simcraft.run(model, {"depth": 2}, slow_policy, timeout=1)
        model.build.return_value.respond.assert_not_called()
        model.build.return_value.close.assert_called_once_with()

    def test_step_limit_does_not_issue_an_extra_policy_call(self):
        model = queue(boundary(0, "r"), boundary(1, "s"))
        decide = Mock(side_effect=choose)
        with self.assertRaisesRegex(RuntimeError, "decision limit"):
            simcraft.run(model, {"depth": 2}, decide, limit=1)
        decide.assert_called_once()
        model.build.return_value.respond.assert_called_once_with("r", {"capacity": 1})
        model.build.return_value.close.assert_called_once_with()

    def test_model_and_policy_exceptions_release_the_runtime(self):
        for phase in ("advance", "policy", "respond", "finish"):
            with self.subTest(phase=phase):
                model = queue()
                runtime = model.build.return_value
                decide = Mock(side_effect=choose)
                hooks = {"advance": runtime.advance, "policy": decide, "respond": runtime.respond,
                         "finish": model.finish}
                hooks[phase].side_effect = LookupError(phase)
                with self.assertRaisesRegex(LookupError, phase):
                    simcraft.run(model, {"depth": 2}, decide)
                runtime.close.assert_called_once_with()

    @unittest.skipUnless(os.environ.get("OPTPILOT_TEST_SIMCRAFT_PYTHON"), "Set the optional SDK interpreter.")
    def test_frozen_bridge_switches_the_real_queue_away_from_its_default_policy(self):
        # Execute the isolated file exactly as a grader would, without importing Core.
        check = """
import json, runpy, sys
sys.path.insert(0, sys.argv[2])
from worker import installed_sdk
installed_sdk()
import model
native = model.build()
try:
    native.advance(4)
    baseline = model.finish(native)
finally:
    native.close()
run = runpy.run_path(sys.argv[1])["run"]
changed = run(model, model.INITIAL, lambda observation: 2)
print(json.dumps([baseline["metrics"], changed["metrics"], len(changed["decisions"]), "optpilot" in sys.modules]))
"""
        source = Path(__file__).resolve().parents[2] / "catalog" / "simcraft_queue" / "simulation"
        result = subprocess.run(
            [os.environ["OPTPILOT_TEST_SIMCRAFT_PYTHON"], "-I", "-B", "-c", check, simcraft.__file__, source],
            check=True, text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(json.loads(result.stdout), [
            {"completed": 4, "backlog": 2, "waiting": 14}, {"completed": 6, "backlog": 0, "waiting": 6}, 4, False,
        ])
