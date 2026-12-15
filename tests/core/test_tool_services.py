"""Generator tool admission and runner provider/recovery boundaries."""

from copy import deepcopy
from unittest.mock import Mock, patch
import unittest

import test_evaluation_trial_submissions as fixture
from test_function_runtime import raw_output
from optpilot._generator_services import GeneratorTrialGateway
from optpilot._tool_services import check_tool_recovery, resolve_tool_backends
from optpilot.docker_tool_backend import DockerToolBackend


class ToolServiceTests(unittest.TestCase):
    setUp = fixture.EvaluationTrialSubmissionTest.setUp
    save = fixture.EvaluationTrialSubmissionTest.save
    launch = fixture.EvaluationTrialSubmissionTest.launch

    def request(self, **changes):
        return {"id": "tool", "method": "use_tool", "params": {"backend": "tools", "tool": "echo",
                                                                 "arguments": {"x": 2}, **changes}}

    def gateway(self, broker=None):
        return GeneratorTrialGateway(self.store, "evaluation", permission_backend=self.backend, tool_broker=broker)

    def test_gateway_preserves_tool_value_and_replays_without_trial_lookup(self):
        broker = Mock()
        broker.execute.return_value = {"outcome": "ok", "value": [2, None, {"x": "y"}]}
        gateway, request = self.gateway(broker), self.request()
        result = gateway.dispatch("evaluation-search", request)
        self.assertEqual(result, broker.execute.return_value)
        self.assertEqual(gateway.dispatch("evaluation-search", request), result)
        broker.execute.assert_called_once()

    def test_denied_permission_and_invalid_fields_never_reach_tools(self):
        broker = Mock()
        self.backend.output = raw_output("false")
        result = self.gateway(broker).dispatch("evaluation-search", self.request())
        self.assertEqual(result["error"]["code"], "permission_denied")
        result = self.gateway(broker).dispatch("evaluation-other", self.request(principal="procedure"))
        self.assertEqual(result["error"]["code"], "invalid_params")
        broker.execute.assert_not_called()

    def test_unconfigured_tools_are_explicitly_unsupported(self):
        result = self.gateway().dispatch("evaluation-search", self.request())
        self.assertEqual(result["outcome"], "unsupported")

    def test_unknown_effect_keeps_original_request_retryable(self):
        broker = Mock()
        broker.execute.side_effect = [ValueError("provider response lost after native admission"),
                                     {"outcome": "ok", "value": 4}]
        gateway, request = self.gateway(broker), self.request()
        self.assertEqual(gateway.dispatch("evaluation-search", request)["outcome"], "unconfirmed")
        self.assertEqual(gateway.dispatch("evaluation-search", request), {"outcome": "ok", "value": 4})
        self.assertEqual(broker.execute.call_args_list[0], broker.execute.call_args_list[1])

    def test_resolver_requires_concrete_fixed_provider_and_no_native_probe(self):
        provider = DockerToolBackend(self.root / "tools", resource_store=self.store, image_id="sha256:" + "1" * 64,
            tools={"echo": {"program": self.function, "arguments_schema": True, "result_schema": True}})
        runtime = deepcopy(self.runtime)
        runtime["spec"]["backends"]["tools"] = provider.binding(self.store)
        with patch.object(provider.execution, "_connect", side_effect=AssertionError("preflight native effect")):
            resolution = resolve_tool_backends(self.store, self.version, runtime, {"tools": provider})
        self.assertEqual(resolution["backends"]["tools"]["binding"], runtime["spec"]["backends"]["tools"])
        with self.assertRaisesRegex(ValueError, "concrete isolated"):
            resolve_tool_backends(self.store, self.version, runtime, {"tools": Mock()})
        runtime["spec"]["backends"]["tools"]["config"]["timeout_seconds"] += 1
        with self.assertRaisesRegex(ValueError, "fixed RuntimeSettings"):
            resolve_tool_backends(self.store, self.version, runtime, {"tools": provider})

    def test_recovery_cannot_add_remove_or_replace_tools(self):
        fixed = {"format": "optpilot.tools.v1", "backends": {"tools": {"binding": "fixed"}}}
        run = {"admitted_at": 1, "resolution": {"tools": fixed}}
        check_tool_recovery(run, deepcopy(fixed))
        for changed in (None, {}, {"backends": {"tools": {"binding": "new"}}}):
            with self.assertRaisesRegex(ValueError, "Recovery tools differ"):
                check_tool_recovery(run, changed)
