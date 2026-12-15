"""Typed definition links and known values are checked without execution."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from optpilot._definition_semantics import (
    iter_resource_references,
    iter_version_references,
    validate_definition_links,
    validate_runtime_links,
)
from optpilot.definition_validation import DEFINITION_SCHEMA


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1" / "material"


def document(kind, spec):
    return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": deepcopy(spec)}


class DefinitionSemanticsTests(unittest.TestCase):
    def setUp(self):
        index = json.loads((FIXTURES / "index.json").read_text())
        self.graph = {ref: json.loads((FIXTURES / filename).read_text())
                      for ref, filename in index["definitions"].items()}
        self.runtime = json.loads((FIXTURES / index["runtime"]).read_text())
        self.version_calls = Counter()
        self.resource_calls = Counter()

    def version(self, reference):
        self.version_calls[reference] += 1
        return self.graph[reference]

    def resource(self, resource):
        self.resource_calls[(resource["class"], resource["ref"])] += 1
        return b"verified fixed content whose value is deliberately ignored"

    def validate(self, doc):
        return validate_definition_links(doc, resolve_version=self.version, resolve_resource=self.resource)

    def pair(self):
        return validate_runtime_links(self.runtime, self.graph["material-evaluation/v1"],
                                      resolve_version=self.version, resolve_resource=self.resource)

    def assert_valid(self, doc):
        result = self.validate(doc)
        self.assertTrue(result.valid, result.to_dict())

    def assert_invalid(self, doc, message, path=None):
        result = self.validate(doc)
        self.assertFalse(result.valid)
        self.assertTrue(any(message in issue.message and (path is None or issue.path == path)
                            for issue in result.errors), result.to_dict())
        return result

    def task(self):
        return self.graph["material-task/v1"]["spec"]

    def interface(self):
        return self.graph["material-interface/v1"]["spec"]

    def candidate(self):
        return self.graph["recipe-a/v1"]

    def binding(self):
        return self.candidate()["spec"]["implementations"][0]["bindings"]["recipe"]

    def program_binding(self, decisions=None):
        program = deepcopy(self.graph["material-search/v1"]["spec"]["program"])
        program["options_schema"] = {"type": "null"}
        return {"kind": "program", "decisions": decisions or ["recipe"], "program": program, "options": None}

    def other_instance(self):
        self.graph["other-task/v1"] = deepcopy(self.graph["material-task/v1"])
        self.graph["other-instance/v1"] = deepcopy(self.graph["material-instance/v1"])
        self.graph["other-instance/v1"]["spec"]["task"] = "other-task/v1"

    def test_approved_material_graph_and_runtime_pair_pass_without_mutation(self):
        original = deepcopy((self.graph, self.runtime))
        for doc in self.graph.values():
            with self.subTest(kind=doc["kind"]):
                self.assert_valid(doc)
        result = self.pair()
        self.assertTrue(result.valid, result.to_dict())
        self.assertEqual((self.graph, self.runtime), original)

    def test_source_reference_interface_fixture_and_semantic_constraints(self):
        fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1" / "source-references" / "interface.json"
        spec = json.loads(fixture_path.read_text())
        self.assert_valid(document("EnvironmentInterface", spec))

        cases = []
        missing_event = deepcopy(spec)
        missing_event["events"]["cargo_loaded"]["source_references"][0]["source_event"] = "unknown"
        cases.append((missing_event, "unknown source event"))
        wrong_output = deepcopy(spec)
        wrong_output["events"]["cargo_loaded"]["schema"]["properties"]["arrival_message_ids"] = {"type": "array", "items": {"type": "integer"}}
        cases.append((wrong_output, "required array of strings"))
        wrong_identity = deepcopy(spec)
        wrong_identity["events"]["vehicle_arrived"]["schema"]["properties"]["arrival_id"] = {"type": "integer"}
        cases.append((wrong_identity, "required string"))
        exposed_source_ids = deepcopy(spec)
        exposed_source_ids["events"]["cargo_loaded"]["schema"]["properties"]["arrival_ids"] = {"type": "array", "items": {"type": "string"}}
        cases.append((exposed_source_ids, "omit source_ids_field"))
        for changed, expected in cases:
            with self.subTest(expected=expected):
                self.assert_invalid(document("EnvironmentInterface", changed), expected)

    def test_structural_errors_do_not_invoke_resolvers(self):
        result = self.validate({"kind": "Candidate", "spec": {}})
        self.assertFalse(result.valid)
        self.assertEqual(self.version_calls, {})
        self.assertEqual(self.resource_calls, {})

    def test_version_slots_are_typed_and_do_not_guess_business_strings(self):
        evaluation = self.graph["material-evaluation/v1"]
        evaluation["spec"]["procedure_options"]["hidden"] = "unregistered/v1"
        refs = list(iter_version_references(evaluation))
        self.assertIn(("$.spec.instances[0]", "material-suite/v1", ("TaskInstance", "TaskSuite")), refs)
        self.assertIn(("$.spec.participants.search", "material-search/v1", ("Candidate", "CandidateGenerator")), refs)
        self.assertIn(("$.spec.assignments[0].instances[0]", "material-instance/v1", ("TaskInstance",)), refs)
        self.assertIn(("$.spec.trials.search.instances[0]", "material-instance/v1", ("TaskInstance",)), refs)
        self.assertNotIn("unregistered/v1", [ref for _, ref, _ in refs])
        self.assertEqual(list(iter_version_references(self.runtime)), [])

    def test_only_exact_resource_tags_in_business_values_are_resolved(self):
        generator = self.graph["material-search/v1"]
        generator["spec"]["program"]["options_schema"] = True
        generator["spec"]["options"] = {
            "nested": [{"class": "File", "ref": "readable-file"}],
            "directory": {"class": "Directory", "ref": "readable-directory"},
            "plain": "not-a-version-or-resource",
            "extra": {"class": "File", "ref": "not-an-exact-tag", "meaning": "business"},
        }
        refs = dict(iter_resource_references(generator))
        self.assertEqual(refs["$.spec.options.nested[0]"], {"class": "File", "ref": "readable-file"})
        self.assertIn("$.spec.program.source", refs)
        self.assertNotIn("$.spec.options.extra", refs)
        self.assert_valid(generator)
        self.assertEqual(self.version_calls, {})
        self.assertEqual(self.resource_calls[("File", "readable-file")], 1)
        self.assertNotIn(("File", "not-an-exact-tag"), self.resource_calls)

    def test_schema_literals_examples_and_defaults_are_never_resources(self):
        interface = self.graph["material-interface/v1"]
        interface["spec"]["operations"]["synthesize_and_measure"]["arguments_schema"] = {
            "const": {"class": "File", "ref": "schema-constant"},
            "default": {"class": "Directory", "ref": "schema-default"},
            "examples": [{"class": "File", "ref": "schema-example"}],
        }
        self.assertEqual(list(iter_resource_references(interface)), [])
        self.assertEqual(list(iter_version_references(interface)), [])
        self.assert_valid(interface)
        self.assertEqual(self.resource_calls, {})

    def test_missing_inaccessible_and_wrong_kind_versions_have_reference_paths(self):
        environment = self.graph["material-lab/v1"]
        environment["spec"]["environment_interface"] = "missing/v1"
        self.assert_invalid(environment, "missing or inaccessible", "$.spec.environment_interface")
        self.graph["missing/v1"] = document("TaskSuite", {"name": "wrong type", "instances": []})
        self.assert_invalid(environment, "must have kind EnvironmentInterface", "$.spec.environment_interface")
        with patch.object(self, "version", side_effect=PermissionError("read denied")):
            self.assert_invalid(environment, "read denied", "$.spec.environment_interface")

    def test_inaccessible_source_and_tagged_resources_report_their_locations(self):
        generator = self.graph["material-search/v1"]
        generator["spec"]["program"]["options_schema"] = True
        generator["spec"]["options"] = {"file": {"class": "File", "ref": "private-file"}}
        with patch.object(self, "resource", side_effect=PermissionError("artifact denied")):
            result = self.validate(generator)
        self.assertFalse(result.valid)
        self.assertEqual({issue.path for issue in result.errors},
                         {"$.spec.program.source", "$.spec.options.file"})
        self.assertTrue(all("artifact denied" in issue.message for issue in result.errors))

    def test_dependency_dag_is_memoized_and_malicious_cycles_terminate(self):
        self.assert_valid(self.graph["material-evaluation/v1"])
        self.assertTrue(all(count == 1 for count in self.version_calls.values()))
        self.assertTrue(all(count == 1 for count in self.resource_calls.values()))
        malicious = deepcopy(self.graph["material-task/v1"])
        malicious["spec"]["environment_interface"] = "cycle"
        result = validate_definition_links(malicious, resolve_version=lambda _: malicious,
                                           resolve_resource=lambda _: None)
        self.assertFalse(result.valid)
        self.assertTrue(any("cyclic version dependency" in issue.message for issue in result.errors))

    def test_adapter_and_backend_program_options_are_implicitly_null(self):
        for field in ("implementation", "backend"):
            with self.subTest(field=field):
                environment = deepcopy(self.graph["material-lab/v1"])
                program = (environment["spec"]["implementation"] if field == "implementation"
                           else environment["spec"]["backends"]["lab"]["adapter"])
                program["options_schema"] = {"type": "object"}
                self.assert_invalid(environment, "implicit null program options")
        self.runtime["spec"]["backends"]["compute"]["adapter"]["options_schema"] = False
        self.assert_invalid(self.runtime, "implicit null program options")

    def test_known_options_are_validated_but_adapter_config_is_not_inferred(self):
        evaluation = deepcopy(self.graph["material-evaluation/v1"])
        evaluation["spec"]["procedure_options"]["repetitions"] = 0
        self.assert_invalid(evaluation, "program options", "$.spec.procedure_options.repetitions")
        environment = self.graph["material-lab/v1"]
        environment["spec"]["config"] = ["unknown Adapter-specific business config"]
        environment["spec"]["backends"]["lab"]["config"] = 7
        self.assert_valid(environment)

    def test_business_schema_external_dependency_errors_never_download(self):
        generator = self.graph["material-search/v1"]
        generator["spec"]["program"]["options_schema"] = {"$ref": "https://example.invalid/options.json"}
        with patch("urllib.request.urlopen", side_effect=AssertionError("network access")), \
             patch("socket.create_connection", side_effect=AssertionError("network access")):
            self.assert_invalid(generator, "missing JSON Schema dependency", "$.spec.options")

    def test_local_business_schema_references_validate_values(self):
        generator = self.graph["material-search/v1"]
        generator["spec"]["program"]["options_schema"] = {
            "$defs": {"count": {"type": "integer", "minimum": 1}}, "$ref": "#/$defs/count",
        }
        generator["spec"]["options"] = 2
        self.assert_valid(generator)
        generator["spec"]["options"] = 0
        self.assert_invalid(generator, "program options", "$.spec.options")

    def test_recursive_business_schemas_terminate_and_valid_recursive_values_pass(self):
        generator = self.graph["material-search/v1"]
        generator["spec"]["program"]["options_schema"] = {
            "$id": "https://schemas.example/root",
            "$defs": {"a": {"$id": "a", "$ref": "b"}, "b": {"$id": "b", "$ref": "a"}},
            "$ref": "a",
        }
        self.assert_invalid(generator, "cannot evaluate JSON Schema", "$.spec.options")
        generator["spec"]["program"]["options_schema"] = {
            "type": "object", "properties": {"next": {"$ref": "#"}}, "additionalProperties": False,
        }
        generator["spec"]["options"] = {"next": {"next": {}}}
        self.assert_valid(generator)

    def test_task_operations_modes_sources_triggers_and_recipients_are_checked(self):
        cases = (
            (lambda t: t["decisions"]["recipe"]["operations"].append("missing"), "not declared by the interface"),
            (lambda t: t["decisions"]["recipe"].update(call_mode="both"), "call mode exceeds"),
            (lambda t: t["score"]["sources"]["calls"].update(name="missing"), "unknown calls name"),
            (lambda t: t["stop"]["schedule"]["on"][0].update(name="missing"), "unknown call trigger"),
            (lambda t: t["stop"]["schedule"]["on"][0].update(kind="request"), "request-capable operation"),
        )
        for mutate, message in cases:
            with self.subTest(message=message):
                task = deepcopy(self.graph["material-task/v1"])
                mutate(task["spec"])
                self.assert_invalid(task, message)
        task = deepcopy(self.graph["material-task/v1"])
        task["spec"]["reward"] = {**deepcopy(task["spec"]["score"]), "schedule": {"at_start": True},
                                    "recipients": ["unknown-decision"]}
        del task["spec"]["reward"]["interpretation"]
        self.assert_invalid(task, "unknown decision", "$.spec.reward.recipients[0]")

    def test_each_operation_must_support_decision_mode(self):
        self.interface()["operations"]["second"] = {"arguments_schema": True, "result_schema": True,
                                                    "call_mode": "on_request"}
        self.task()["decisions"]["recipe"]["operations"].append("second")
        self.assert_invalid(self.graph["material-task/v1"], "call mode exceeds operation 'second'")

    def test_candidate_requires_unique_tasks_and_exact_decision_coverage(self):
        candidate = deepcopy(self.candidate())
        candidate["spec"]["implementations"].append(deepcopy(candidate["spec"]["implementations"][0]))
        self.assert_invalid(candidate, "more than one implementation", "$.spec.implementations[1].task")
        for replacement, message in (({}, "uncovered Task decisions"),
                                     ({"first": self.binding(), "second": self.binding()}, "covered more than once"),
                                     ({"unknown": {**self.binding(), "decision": "unknown"}}, "unknown decision")):
            with self.subTest(message=message):
                candidate = deepcopy(self.candidate())
                candidate["spec"]["implementations"][0]["bindings"] = replacement
                self.assert_invalid(candidate, message)
        candidate = deepcopy(self.candidate())
        candidate["spec"]["implementations"][0]["bindings"] = {"program": self.program_binding(["recipe", "recipe"])}
        self.assert_invalid(candidate, "covered more than once")

    def test_program_binding_information_groups_use_decision_name_default(self):
        self.task()["decisions"]["other"] = deepcopy(self.task()["decisions"]["recipe"])
        self.candidate()["spec"]["implementations"][0]["bindings"] = {
            "program": self.program_binding(["recipe", "other"]),
        }
        self.assert_invalid(self.candidate(), "share one information_group")
        for decision in self.task()["decisions"].values():
            decision["information_group"] = "shared"
        self.assert_valid(self.candidate())

    def test_fixed_values_invocation_modes_and_operation_membership(self):
        cases = (
            (lambda b: b["value"].update(temperature=1), "fixed Candidate value"),
            (lambda b: b.update(invoke={"when": "on_request"}), "invocation requires"),
            (lambda b: b["invoke"].update(operation="unknown"), "outside the decision"),
        )
        for mutate, message in cases:
            with self.subTest(message=message):
                candidate = deepcopy(self.candidate())
                mutate(candidate["spec"]["implementations"][0]["bindings"]["recipe"])
                self.assert_invalid(candidate, message)

    def test_no_map_constants_match_every_eligible_requested_operation(self):
        operation = self.interface()["operations"]["synthesize_and_measure"]
        operation["call_mode"] = "on_request"
        self.interface()["operations"]["second"] = {"arguments_schema": {"type": "null"},
                                                    "result_schema": True, "call_mode": "on_request"}
        decision = self.task()["decisions"]["recipe"]
        decision["call_mode"] = "on_request"
        decision["operations"].append("second")
        self.binding()["invoke"] = {"when": "on_request"}
        self.assert_invalid(self.candidate(), "operation 'second' arguments")
        decision["map"] = deepcopy(decision["arguments_scope"])
        self.assert_valid(self.candidate())  # A function's unknown output is checked at execution.

    def test_task_instance_parameters_and_background_arguments_are_checked(self):
        instance = deepcopy(self.graph["material-instance/v1"])
        instance["spec"]["parameters"]["target"] = "wrong"
        self.assert_invalid(instance, "TaskInstance parameters", "$.spec.parameters.target")
        instance = deepcopy(self.graph["material-instance/v1"])
        instance["spec"]["background"]["prepare"] = [{"operation": "synthesize_and_measure", "arguments": None}]
        self.assert_invalid(instance, "preparation arguments", "$.spec.background.prepare[0].arguments")
        instance["spec"]["background"]["prepare"][0]["operation"] = "unknown"
        self.assert_invalid(instance, "unknown preparation operation")
        instance["spec"]["background"]["prepare"][0]["operation"] = "synthesize_and_measure"
        self.interface()["operations"]["synthesize_and_measure"]["call_mode"] = "on_request"
        self.task()["decisions"]["recipe"]["call_mode"] = "on_request"
        self.assert_invalid(instance, "preparation requires a proactive")

    def test_background_program_options_decision_and_context_sources(self):
        instance = deepcopy(self.graph["material-instance/v1"])
        program = self.program_binding()["program"]
        instance["spec"]["background"]["programs"]["maintain"] = {
            "program": program, "options": 1, "decision": deepcopy(self.task()["decisions"]["recipe"]),
            "context": deepcopy(self.task()["context"]),
        }
        self.assert_invalid(instance, "program options", "$.spec.background.programs.maintain.options")
        background = instance["spec"]["background"]["programs"]["maintain"]
        background["options"] = None
        background["context"]["sources"] = {"event": {"kind": "events", "name": "unknown",
                                                        "take": "latest", "window": "system"}}
        background["decision"]["operations"] = ["unknown"]
        result = self.validate(instance)
        self.assertFalse(result.valid)
        self.assertTrue(any("unknown events name" in issue.message for issue in result.errors))
        self.assertTrue(any("not declared by the interface" in issue.message for issue in result.errors))

    def test_mixed_task_suite_expands_memberships_without_requiring_every_environment(self):
        self.other_instance()
        evaluation = self.graph["material-evaluation/v1"]
        evaluation["spec"]["instances"].append("other-instance/v1")
        self.graph["material-suite/v1"]["spec"]["instances"].append("other-instance/v1")
        evaluation["spec"]["trials"]["search"]["instances"].append("other-instance/v1")
        # An available diagnostic instance need not be assigned or measured.
        evaluation["spec"]["environments"] = {}
        self.assert_valid(evaluation)
        evaluation["spec"]["assignments"][0]["instances"].append("other-instance/v1")
        self.assert_invalid(evaluation, "has no implementation")

    def test_evaluation_names_memberships_and_trial_roles(self):
        self.other_instance()
        cases = (
            (lambda e: e["assignments"][0].update(participant="unknown"), "unknown Evaluation participant"),
            (lambda e: e["assignments"][0]["instances"].append("other-instance/v1"), "outside Evaluation.instances"),
            (lambda e: e["trials"].update(recipe_a=deepcopy(e["trials"]["search"])), "requires a CandidateGenerator"),
            (lambda e: e["trials"]["search"]["instances"].append("other-instance/v1"), "outside Evaluation.instances"),
            (lambda e: e["budget"]["limits"][0].update(participant="unknown"), "unknown Evaluation participant"),
        )
        for mutate, message in cases:
            with self.subTest(message=message):
                evaluation = deepcopy(self.graph["material-evaluation/v1"])
                mutate(evaluation["spec"])
                self.assert_invalid(evaluation, message)

    def test_standalone_runtime_checks_backend_names_without_inventing_roles(self):
        self.runtime["spec"]["participants"]["opaque-name"] = {"candidate": "compute"}
        self.assert_valid(self.runtime)
        self.runtime["spec"]["participants"]["opaque-name"]["candidate"] = "missing"
        self.assert_invalid(self.runtime, "not declared in RuntimeSettings.backends",
                            "$.spec.participants.opaque-name.candidate")

    def test_runtime_pair_participant_roles_and_generator_backend(self):
        self.runtime["spec"]["participants"]["extra"] = {}
        self.runtime["spec"]["participants"]["recipe_a"] = {"generator": "compute"}
        del self.runtime["spec"]["participants"]["search"]
        result = self.pair()
        self.assertFalse(result.valid)
        messages = " ".join(issue.message for issue in result.errors)
        self.assertIn("not declared in Evaluation", messages)
        self.assertIn("only allowed for CandidateGenerator", messages)
        self.assertIn("requires a generator backend", messages)
        self.assertTrue(all(issue.path.startswith("$.runtime") for issue in result.errors))

    def test_runtime_direct_candidate_requires_backend_for_any_program_implementation(self):
        self.other_instance()
        self.candidate()["spec"]["implementations"].append({
            "task": "other-task/v1", "bindings": {"program": self.program_binding()},
        })
        # The ProgramBinding is outside the presently assigned Task; still required.
        result = self.pair()
        self.assertFalse(result.valid)
        self.assertTrue(any(issue.path == "$.runtime.spec.participants.recipe_a.candidate"
                            for issue in result.errors), result.to_dict())
        self.runtime["spec"]["participants"]["recipe_a"] = {"candidate": "compute"}
        self.assertTrue(self.pair().valid)
        # Generator-only runtime remains valid until a generated program is started.
        self.assertNotIn("candidate", self.runtime["spec"]["participants"]["search"])

    def test_runtime_pair_requires_the_two_expected_document_kinds(self):
        result = validate_runtime_links(self.graph["material-interface/v1"], self.graph["material-evaluation/v1"],
                                        resolve_version=self.version, resolve_resource=self.resource)
        self.assertFalse(result.valid)
        self.assertTrue(any(issue.path == "$.runtime.kind" and "expected RuntimeSettings" in issue.message
                            for issue in result.errors))


if __name__ == "__main__":
    unittest.main()
