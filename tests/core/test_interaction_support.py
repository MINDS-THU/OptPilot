"""The bounded PR06 runner refuses unsupported schedules before effects."""

from copy import deepcopy
from types import SimpleNamespace
import unittest

import test_batch_support as fixtures
from optpilot._batch_support import require_interaction_support, validate_batch_support, validate_interaction_support
from optpilot._experiment_store import database
from optpilot._interaction_runner import _function_budget_meters
from optpilot.definition_store import read_definition


class InteractionSupportTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.BatchSupportTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store

    def program(self, task=None):
        task = deepcopy(task or self.f.f.task_doc)
        binding = {"kind": "program", "decisions": ["choose"], "program": self.f.f.fixture.program, "options": None}
        self.f.replace_task(task, binding=binding)
        self.f.runtime["spec"] = {"backends": {"b": {"adapter": self.f.f.fixture.program, "config": None, "credentials": {}}},
                                  "participants": {"participant": {"candidate": "b"}}}
        return self.f.save(self.f.evaluation)

    def check(self, ref):
        return validate_interaction_support(self.store, ref, self.f.runtime)

    def test_program_accepted_only_by_interaction_gate_without_runtime_effects(self):
        ref = self.program()
        self.assertTrue(self.check(ref).valid)
        self.assertFalse(validate_batch_support(self.store, ref, self.f.runtime).valid)
        self.assertIsNone(require_interaction_support(self.store, ref, self.f.runtime))
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_cumulative_function_budget_requires_covered_meter_and_provider_path(self):
        ref = self.program()
        evaluation = read_definition(self.store, ref)["document"]
        meter = {"unit": "invocation", "enforcement": ["admission", "hard"]}
        evaluation["spec"]["budget"]["limits"] = [{"meter": "invocations", "limit": 1, "enforcement": "hard"}]
        ref = self.f.save(evaluation)
        functions = SimpleNamespace(describe=lambda: {"meters": {"invocations": meter}}, budget_usage=lambda *_: [])
        procedure = SimpleNamespace(describe=lambda: {"meters": {}})
        candidate = SimpleNamespace(describe=lambda: {"meters": {}})

        def supported(**changes):
            options = {"generator_backend": None, "background_backend": None, "tool_backends": None, "environment": None}
            return _function_budget_meters(self.store, ref, functions, candidate, procedure, **(options | changes))

        self.assertFalse(self.check(ref).valid)
        self.assertEqual(supported(), {"invocations": meter})
        self.assertTrue(validate_interaction_support(self.store, ref, self.f.runtime, budget_meters=supported()).valid)
        self.assertEqual(supported(generator_backend=object()), {})
        self.assertEqual(supported(background_backend=object()), {})
        self.assertEqual(supported(tool_backends={"tool": object()}), {})
        candidate.describe = lambda: {"meters": {"invocations": meter}}
        self.assertEqual(supported(), {})
        candidate.describe = lambda: {"meters": {}}
        del functions.budget_usage
        self.assertEqual(supported(), {})

    def test_wired_continuous_observations_pass_the_interaction_gate(self):
        task = deepcopy(self.f.f.task_doc)
        # The original fixture deliberately shares context and observe; create
        # a new authored observation object instead of mutating its context.
        task["spec"]["decisions"]["choose"]["observe"] = {**task["spec"]["decisions"]["choose"]["observe"], "delivery": "continuous"}
        result = self.check(self.program(task))
        self.assertTrue(result.valid)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_executions").fetchone()[0], 0)

    def test_request_sources_allowed_in_observation_but_not_common_context(self):
        task = deepcopy(self.f.f.task_doc)
        task["spec"]["decisions"]["choose"]["observe"] = {**task["spec"]["decisions"]["choose"]["observe"],
            "sources": {"r": {"kind": "request", "missing": "pass"}}}
        self.assertTrue(self.check(self.program(task)).valid)
        task["spec"]["context"] = {**task["spec"]["context"], "sources": {"r": {"kind": "request", "missing": "pass"}}}
        result = self.check(self.program(task))
        self.assertTrue(any("context.sources.r" in issue.path for issue in result.errors))

    def test_interactive_check_can_declare_a_request_source_for_its_request_trigger(self):
        task = self.f.f.task_doc
        check = {"sources": {"request": {"kind": "request", "missing": "pass"}}, "compute": self.f.f.function}
        background = {"prepare": [], "checks": [check], "programs": {}}
        self.f.replace_task(task, background=background)
        self.assertTrue(any(".checks[0].sources.request" in issue.path for issue in
                            self.check(self.f.save(self.f.evaluation)).errors))

        check["schedule"] = {"on": [{"kind": "request", "name": "work"}]}
        self.f.replace_task(task, background=background)
        evaluation = self.f.save(self.f.evaluation)
        self.assertTrue(self.check(evaluation).valid)
        self.assertFalse(validate_batch_support(self.store, evaluation, self.f.runtime).valid)

    def test_program_backend_and_system_clock_stop_are_checked(self):
        ref = self.program()
        self.f.runtime["spec"]["participants"] = {}
        self.assertFalse(self.check(ref).valid)
        task = deepcopy(self.f.f.task_doc)
        task["spec"]["stop"] = {"sources": {}, "compute": self.f.f.function, "schedule": {"at_start": True}}
        ref = self.program(task)
        self.assertFalse(any(".stop" in issue.path for issue in self.check(ref).errors))
        task["spec"]["stop"]["schedule"] = {"every": {"clock": "system", "seconds": 1}}
        ref = self.program(task)
        self.assertTrue(self.check(ref).valid)
        self.assertFalse(validate_batch_support(self.store, ref, self.f.runtime).valid)
        self.assertFalse(validate_interaction_support(self.store, ref, self.f.runtime,
            shared_callback=True).valid)

        task["spec"]["stop"]["schedule"]["on"] = [{"kind": "event", "name": "sensor"}]
        ref = self.program(task)
        self.assertTrue(any(issue.path.endswith(".stop.schedule.every") for issue in self.check(ref).errors))

        task = deepcopy(self.f.f.task_doc)
        task["spec"]["reward"] = {"sources": {}, "compute": self.f.f.function, "schema": True,
            "recipients": ["choose"], "schedule": {"every": {"clock": "system", "seconds": 1}}}
        self.assertTrue(any(issue.path.endswith(".reward.schedule.every")
            for issue in self.check(self.program(task)).errors))

        task = deepcopy(self.f.f.task_doc)
        self.f.replace_task(task, background={"prepare": [], "checks": [{"sources": {},
            "compute": self.f.f.function, "schedule": {"every": {"clock": "system", "seconds": 1}}}], "programs": {}})
        self.assertTrue(any("checks[0].schedule.every" in issue.path
            for issue in self.check(self.f.save(self.f.evaluation)).errors))


if __name__ == "__main__":
    unittest.main()
