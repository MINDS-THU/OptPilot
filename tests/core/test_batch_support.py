"""M2 support is checked against fixed definitions before producing effects."""

from copy import deepcopy
import unittest

import test_evaluation_measurements as fixture
from optpilot._batch_support import require_batch_support, validate_batch_support
from optpilot._experiment_store import database
from optpilot.definition_store import read_definition


class BatchSupportTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.EvaluationMeasurementTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.runtime = fixture.document("RuntimeSettings", {"backends": {}, "participants": {}})
        self.evaluation = deepcopy(self.f.evaluation_doc)
        environment = self.f.fixture.save_environment("independent", mode="create")
        self.evaluation["spec"]["environments"] = {"": environment}
        self.counter = 0

    def save(self, document):
        self.counter += 1
        return self.f.save(document, "support-" + str(self.counter))

    def check(self, **kwargs):
        return validate_batch_support(self.store, self.save(self.evaluation), self.runtime, **kwargs)

    def replace_task(self, task, *, background=None, binding=None):
        task_ref = self.save(task)
        instance = deepcopy(self.f.instance_doc)
        instance["spec"]["task"] = task_ref
        if background is not None:
            instance["spec"]["background"] = background
        instance_ref = self.save(instance)
        candidate = deepcopy(self.f.candidate_doc)
        candidate["spec"]["implementations"][0]["task"] = task_ref
        if binding is not None:
            candidate["spec"]["implementations"][0]["bindings"]["fixed"] = binding
        candidate_ref = self.save(candidate)
        self.evaluation["spec"].update(instances=[instance_ref], participants={"participant": candidate_ref},
                                       assignments=[{"participant": "participant", "instances": [instance_ref]}])
        return instance_ref

    def test_fixed_values_initial_checks_and_empty_names_supported_without_writes(self):
        background = {"prepare": [], "checks": [{"sources": {}, "compute": self.f.function}], "programs": {}}
        self.replace_task(self.f.task_doc, background=background)
        ref = self.save(self.evaluation)
        before = deepcopy(read_definition(self.store, ref))
        with database(self.store) as db:
            counts = [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                      for table in ("evaluation_requests", "evaluation_connections", "evaluation_executions")]
        self.assertTrue(validate_batch_support(self.store, ref, self.runtime, environment="").valid)
        self.assertIsNone(require_batch_support(self.store, ref, self.runtime))
        self.assertEqual(read_definition(self.store, ref), before)
        with database(self.store) as db:
            self.assertEqual(counts, [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                                     for table in ("evaluation_requests", "evaluation_connections", "evaluation_executions")])

    def test_connect_unknown_and_ambiguous_selection(self):
        self.evaluation["spec"]["environments"]["shared"] = self.f.fixture.environment
        self.assertIn("ambiguous", self.check().errors[0].message)
        self.assertTrue(self.check(environment="").valid)
        self.assertIn("mode=create", self.check(environment="shared").errors[0].message)
        self.assertIn("not declared", self.check(environment="missing").errors[0].message)

    def test_proactive_half_of_both_mode_is_supported(self):
        task = deepcopy(self.f.task_doc)
        task["spec"]["decisions"]["choose"]["call_mode"] = "both"
        self.replace_task(task)
        self.assertTrue(self.check().valid)

    def test_suite_expansion_checks_unassigned_member_interface(self):
        task = deepcopy(self.f.task_doc)
        interface = fixture.document("EnvironmentInterface", {"operations": {"work": {
            "call_mode": "proactive", "arguments_schema": True, "result_schema": True}}, "events": {}})
        task["spec"]["environment_interface"] = self.save(interface)
        instance = deepcopy(self.f.instance_doc)
        instance["spec"]["task"] = self.save(task)
        incompatible = self.save(instance)
        suite = self.save(fixture.document("TaskSuite", {"name": "mixed", "instances": [self.f.instance, incompatible]}))
        self.evaluation["spec"]["instances"] = [suite]
        result = self.check()
        self.assertFalse(result.valid)
        self.assertTrue(any("EnvironmentInterface" in issue.message for issue in result.errors))

    def test_background_prepare_programs_and_schedule_rejected_by_exact_path(self):
        background = {"prepare": [{"operation": "work", "arguments": 1}],
                      "checks": [{"sources": {}, "compute": self.f.function, "schedule": {"at_end": True}}],
                      "programs": {"": {"program": self.f.fixture.program, "options": None,
                                           "decision": self.f.task_doc["spec"]["decisions"]["choose"],
                                           "context": self.f.task_doc["spec"]["context"]}}}
        self.replace_task(self.f.task_doc, background=background)
        paths = [issue.path for issue in self.check().errors]
        for expected in (".prepare", ".programs", ".schedule"):
            self.assertTrue(any(path.endswith(expected) for path in paths), paths)

    def test_reward_stop_and_limits_are_not_silently_ignored(self):
        task = deepcopy(self.f.task_doc)
        task["spec"]["reward"] = {"sources": {}, "compute": self.f.function, "schema": True,
                                     "schedule": {"at_end": True}, "recipients": ["choose"]}
        task["spec"]["stop"] = {"sources": {}, "compute": self.f.function, "schedule": {"at_start": True}}
        self.replace_task(task)
        self.evaluation["spec"]["budget"]["limits"] = [{"meter": "wall_time_seconds", "limit": 1, "enforcement": "hard"}]
        result = self.check()
        self.assertEqual(len(result.errors), 3)
        ref = self.save(self.evaluation)
        with self.assertRaisesRegex(ValueError, "Unsupported M2.*limits"):
            require_batch_support(self.store, ref, self.runtime)

    def test_program_binding_runtime_roles_checked_and_supported_shape_still_rejected(self):
        binding = {"kind": "program", "decisions": ["choose"], "program": self.f.fixture.program, "options": None}
        self.replace_task(self.f.task_doc, binding=binding)
        self.assertTrue(any("candidate backend" in issue.message for issue in self.check().errors))
        self.runtime["spec"] = {"backends": {"b": {"adapter": self.f.fixture.program, "config": None, "credentials": {}}},
                                "participants": {"participant": {"candidate": "b"}}}
        self.assertTrue(any("ProgramBindings" in issue.message for issue in self.check().errors))

    def test_on_request_and_interactive_sources_rejected(self):
        task = deepcopy(self.f.task_doc)
        task["spec"]["decisions"]["choose"]["call_mode"] = "on_request"
        task["spec"]["context"]["sources"] = {"r": {"kind": "request", "missing": "pass"}}
        binding = {"kind": "value", "decision": "choose", "value": 0, "invoke": {"when": "on_request"}}
        self.replace_task(task, binding=binding)
        result = self.check()
        self.assertTrue(any("on_start" in issue.message for issue in result.errors))
        self.assertTrue(any("Sources" in issue.message for issue in result.errors))

    def test_generators_and_trials_rejected_without_executing_programs(self):
        generator = self.save(fixture.document("CandidateGenerator", {"program": self.f.fixture.program, "options": None}))
        self.evaluation["spec"]["participants"] = {"participant": generator}
        self.evaluation["spec"]["trials"] = {"participant": {"instances": [self.f.instance],
            "feedback": self.f.function, "feedback_schema": True}}
        self.runtime["spec"] = {"backends": {"b": {"adapter": self.f.fixture.program, "config": None, "credentials": {}}},
                                "participants": {"participant": {"generator": "b"}}}
        result = self.check()
        self.assertTrue(any("trials" in issue.message for issue in result.errors))
        self.assertTrue(any("generators" in issue.message for issue in result.errors))


if __name__ == "__main__":
    unittest.main()
