"""Pure checks of definition links and known business values.

Resolvers verify immutable content and access on the caller's behalf. This
module performs no storage, network retrieval, Adapter describe calls, or
program execution. Passing these checks does not establish runtime readiness.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Iterator

from .definition_validation import validate_definition_document
from .schema_validation import ValidationIssue, ValidationResult, _json_path


def _version(*kinds):
    return ("version", kinds)


def _array(item):
    return ("array", item)


def _mapping(item):
    return ("mapping", item)


# These are formal authoring slots, not names searched for in arbitrary JSON.
# Schema declarations intentionally have no traversal rule.
_FIELDS = {
    "Environment": {
        "environment_interface": _version("EnvironmentInterface"), "implementation": "ProgramRef",
        "config": "JSONValue", "backends": _mapping("BackendBinding"),
    },
    "BackendBinding": {"adapter": "ProgramRef", "config": "JSONValue"},
    "Task": {
        "environment_interface": _version("EnvironmentInterface"), "decisions": _mapping("Decision"),
        "context": "Projection", "score": "Score", "reward": "Reward", "stop": "Stop",
    },
    "Decision": {"arguments_scope": "FunctionRef", "map": "FunctionRef",
                 "observe": "Observation", "response": "Projection"},
    "Projection": {"project": "FunctionRef"},
    "Observation": {"project": "FunctionRef"},
    "Score": {"compute": "FunctionRef"},
    "Reward": {"compute": "FunctionRef"},
    "Stop": {"compute": "StopCompute"},
    "TaskInstance": {"task": _version("Task"), "parameters": "JSONValue", "background": "Background"},
    "Background": {"prepare": _array("PreparationCall"), "checks": _array("ConditionCheck"),
                   "programs": _mapping("BackgroundProgram")},
    "PreparationCall": {"arguments": "JSONValue"},
    "ConditionCheck": {"compute": "FunctionRef"},
    "BackgroundProgram": {"program": "ProgramRef", "options": "JSONValue",
                          "decision": "Decision", "context": "Projection"},
    "Candidate": {"implementations": _array("CandidateImplementation")},
    "CandidateImplementation": {"task": _version("Task"), "bindings": _mapping("Binding")},
    "ValueBinding": {"value": "JSONValue"},
    "ProgramBinding": {"program": "ProgramRef", "options": "JSONValue"},
    "CandidateGenerator": {"program": "ProgramRef", "options": "JSONValue"},
    "TaskSuite": {"instances": _array(_version("TaskInstance"))},
    "Evaluation": {
        "instances": _array(_version("TaskInstance", "TaskSuite")),
        "participants": _mapping(_version("Candidate", "CandidateGenerator")),
        "assignments": _array("Assignment"), "procedure": "ProgramRef",
        "procedure_options": "JSONValue", "environments": _mapping(_version("Environment")),
        "permissions": "FunctionRef", "trials": _mapping("TrialGrant"),
        "budget": "Budget", "report": "ReportDefinition",
    },
    "Assignment": {"instances": _array(_version("TaskInstance"))},
    "TrialGrant": {"instances": _array(_version("TaskInstance")), "feedback": "FunctionRef"},
    "Budget": {"allocate": "FunctionRef"},
    "ReportDefinition": {"aggregate": "FunctionRef"},
    "RuntimeSettings": {"backends": _mapping("BackendBinding")},
    "ProgramRef": {"source": "ResourceRef"},
    "FunctionRef": {"source": "ResourceRef"},
}


def _nodes(kind, value, path):
    if isinstance(kind, tuple):
        container, item = kind
        if container == "version":
            yield kind, value, path
        elif container == "array":
            for index, child in enumerate(value):
                yield from _nodes(item, child, path + (index,))
        else:
            for key, child in value.items():
                yield from _nodes(item, child, path + (key,))
        return
    if kind == "Binding":
        kind = "ValueBinding" if value["kind"] == "value" else "ProgramBinding"
    if kind == "StopCompute":
        kind = "FunctionRef" if "source" in value else "SystemClockThreshold"
    yield kind, value, path
    for field, child_kind in _FIELDS.get(kind, {}).items():
        if field in value:
            yield from _nodes(child_kind, value[field], path + (field,))


def _document_nodes(document):
    return _nodes(document["kind"], document["spec"], ("spec",))


def iter_version_references(document: dict) -> Iterator[tuple[str, str, tuple[str, ...]]]:
    """Yield declared typed version slots from a structurally valid document."""
    for kind, value, path in _document_nodes(document):
        if isinstance(kind, tuple) and kind[0] == "version":
            yield _json_path(path), value, kind[1]


def _business_resources(value, path):
    pending = [(value, path)]
    while pending:
        node, location = pending.pop()
        if isinstance(node, dict):
            if (set(node) == {"class", "ref"} and node["class"] in ("File", "Directory")
                    and isinstance(node["ref"], str) and node["ref"]):
                yield _json_path(location), node
            else:
                pending.extend((child, location + (key,)) for key, child in reversed(list(node.items())))
        elif isinstance(node, list):
            pending.extend((child, location + (index,)) for index, child in reversed(list(enumerate(node))))


def iter_resource_references(document: dict) -> Iterator[tuple[str, dict]]:
    """Yield sources and exact tagged resources in declared business JSON.

    Input must already be structurally valid. Schema constants/defaults/examples,
    credential strings and untagged business strings are not resource references.
    """
    for kind, value, path in _document_nodes(document):
        if kind == "ResourceRef":
            yield _json_path(path), value
        elif kind == "JSONValue":
            yield from _business_resources(value, path)


def validate_definition_links(
    document: Any, *, resolve_version: Callable[[str], dict], resolve_resource: Callable[[dict], Any],
    _validate_declaration: Callable[[Any], ValidationResult] = validate_definition_document,
) -> ValidationResult:
    """Validate declarations, fixed links, and statically known business values.

    The caller's resolvers verify content identity and read permission. Referenced
    definitions are checked once per reference, including their dependency DAG.
    External business-schema dependencies have no resolver in this interface;
    when needed to validate a value, they produce an explicit dependency error.
    """
    checker = _Checker(resolve_version, resolve_resource, validate_declaration=_validate_declaration)
    errors = checker.check(document)
    return ValidationResult(valid=not errors, errors=errors)


def validate_runtime_links(
    runtime_doc: Any, evaluation_doc: Any, *, resolve_version: Callable[[str], dict],
    resolve_resource: Callable[[dict], Any],
) -> ValidationResult:
    """Check a runtime/evaluation pair without launching or describing backends.

    Paths start with ``$.runtime`` or ``$.evaluation``. Direct Candidates require
    a candidate backend if any implementation contains a ProgramBinding. Future
    generated Candidates are checked at start_candidate, not guessed here.
    """
    checker = _Checker(resolve_version, resolve_resource)
    errors = []
    valid = True
    for label, document, expected in (("runtime", runtime_doc, "RuntimeSettings"),
                                      ("evaluation", evaluation_doc, "Evaluation")):
        issues = checker.check(document)
        if not issues and document["kind"] != expected:
            issues = [ValidationIssue("$.kind", f"expected {expected}, got {document['kind']}")]
        errors.extend(_prefix_issues(issues, f"$.{label}"))
        valid = valid and not issues
    if valid:
        runtime, evaluation = runtime_doc["spec"], evaluation_doc["spec"]
        for name in runtime["participants"]:
            if name not in evaluation["participants"]:
                errors.append(ValidationIssue(_json_path(("runtime", "spec", "participants", name)),
                                              "participant is not declared in Evaluation.participants"))
        for name, reference in evaluation["participants"].items():
            participant = checker.lookup(reference, ("Candidate", "CandidateGenerator"))
            settings = runtime["participants"].get(name, {})
            path = ("runtime", "spec", "participants", name)
            if participant["kind"] == "CandidateGenerator":
                if "generator" not in settings:
                    errors.append(ValidationIssue(_json_path(path + ("generator",)),
                                                  "CandidateGenerator requires a generator backend"))
            else:
                if "generator" in settings:
                    errors.append(ValidationIssue(_json_path(path + ("generator",)),
                                                  "generator backend is only allowed for CandidateGenerator"))
                if _has_program_binding(participant) and "candidate" not in settings:
                    errors.append(ValidationIssue(_json_path(path + ("candidate",)),
                                                  "Candidate with ProgramBinding requires a candidate backend"))
    return ValidationResult(valid=not errors, errors=errors)


def _prefix_issues(issues, prefix):
    return [ValidationIssue(prefix + issue.path[1:], issue.message, issue.schema_path) for issue in issues]


def _has_program_binding(candidate):
    return any(binding["kind"] == "program" for implementation in candidate["spec"]["implementations"]
               for binding in implementation["bindings"].values())


def _no_schema_retrieval(uri):
    from referencing.exceptions import NoSuchResource

    raise NoSuchResource(ref=uri)


class _Checker:
    def __init__(self, resolve_version, resolve_resource, *, validate_declaration=validate_definition_document):
        self.resolve_version = resolve_version
        self.resolve_resource = resolve_resource
        self.validate_declaration = validate_declaration
        self.versions = {}
        self.visiting = set()
        self.resources = {}

    def resolve(self, reference):
        if reference in self.versions:
            return self.versions[reference]
        if reference in self.visiting:
            return None, [ValidationIssue("$", "cyclic version dependency")]
        self.visiting.add(reference)
        try:
            try:
                document = self.resolve_version(reference)
            except Exception as error:
                result = None, [ValidationIssue("$", f"version is missing or inaccessible: {error}")]
            else:
                result = document, self.check(document)
            self.versions[reference] = result
            return result
        finally:
            self.visiting.remove(reference)

    def lookup(self, reference, kinds):
        document, errors = self.versions.get(reference, (None, [True]))
        if not errors and document["kind"] in kinds:
            return document
        return None

    def check(self, document):
        declaration = self.validate_declaration(document)
        if not declaration.valid:
            return declaration.errors
        errors = []
        for path, reference, kinds in iter_version_references(document):
            target, issues = self.resolve(reference)
            if issues:
                errors.extend(ValidationIssue(path, f"reference {reference!r}: {issue.path}: {issue.message}",
                                              issue.schema_path) for issue in issues)
            elif target["kind"] not in kinds:
                errors.append(ValidationIssue(path, f"reference {reference!r} must have kind "
                                              f"{' or '.join(kinds)}; got {target['kind']}"))
        for path, resource in iter_resource_references(document):
            key = (resource["class"], resource["ref"])
            if key not in self.resources:
                try:
                    self.resolve_resource(resource)
                except Exception as error:
                    self.resources[key] = f"resource {resource['ref']!r} is missing or inaccessible: {error}"
                else:
                    self.resources[key] = None
            if self.resources[key]:
                errors.append(ValidationIssue(path, self.resources[key]))
        errors.extend(self.options(document))
        method = getattr(self, "check_" + document["kind"], None)
        if method:
            errors.extend(method(document["spec"]))
        return errors

    def value(self, value, schema, path, schema_location, context):
        from jsonschema import Draft202012Validator
        from referencing import Registry
        from referencing.exceptions import Unresolvable

        try:
            validator = Draft202012Validator(schema, registry=Registry(retrieve=_no_schema_retrieval))
            errors = list(validator.iter_errors(value))
        except Unresolvable as error:
            return [ValidationIssue(_json_path(path),
                                    f"{context}: missing JSON Schema dependency {error.ref!r}; "
                                    "external schemas are never downloaded", schema_location)]
        except (RecursionError, TypeError, ValueError) as error:
            return [ValidationIssue(_json_path(path), f"{context}: cannot evaluate JSON Schema: {error}",
                                    schema_location)]
        return [ValidationIssue(_json_path(path + tuple(error.absolute_path)), f"{context}: {error.message}",
                                schema_location + _json_path(error.absolute_schema_path)[1:]) for error in errors]

    def options(self, document):
        errors = []
        for kind, node, path in _document_nodes(document):
            program_field = {"Environment": "implementation", "BackendBinding": "adapter",
                             "BackgroundProgram": "program", "ProgramBinding": "program",
                             "CandidateGenerator": "program", "Evaluation": "procedure"}.get(kind)
            if not program_field:
                continue
            option_field = "procedure_options" if kind == "Evaluation" else "options"
            no_options = kind in ("Environment", "BackendBinding")
            options = None if no_options else node[option_field]
            location = path + (program_field, "options_schema")
            value_path = location if no_options else path + (option_field,)
            context = "implicit null program options" if no_options else "program options"
            errors.extend(self.value(options, node[program_field]["options_schema"], value_path,
                                     _json_path(location), context))
        return errors

    def interface_for_task(self, task):
        target = self.lookup(task["environment_interface"], ("EnvironmentInterface",))
        return target["spec"] if target else None

    def computation(self, node, interface, path):
        errors = []
        for name, source in node.get("sources", {}).items():
            collection = {"events": "events", "calls": "operations"}.get(source["kind"])
            if collection and source["name"] not in interface[collection]:
                errors.append(ValidationIssue(_json_path(path + ("sources", name, "name")),
                                              f"unknown {source['kind']} name {source['name']!r} in interface"))
        for index, trigger in enumerate(node.get("schedule", {}).get("on", [])):
            collection = "events" if trigger["kind"] == "event" else "operations"
            target = interface[collection].get(trigger["name"])
            location = _json_path(path + ("schedule", "on", index, "name"))
            if target is None:
                errors.append(ValidationIssue(location, f"unknown {trigger['kind']} trigger {trigger['name']!r}"))
            elif trigger["kind"] == "request" and target["call_mode"] == "proactive":
                errors.append(ValidationIssue(location, "request trigger requires a request-capable operation"))
        return errors

    def decision(self, decision, interface, path):
        errors = []
        modes = {"proactive": {"proactive"}, "on_request": {"on_request"},
                 "both": {"proactive", "on_request"}}
        for index, name in enumerate(decision["operations"]):
            operation = interface["operations"].get(name)
            if operation is None:
                errors.append(ValidationIssue(_json_path(path + ("operations", index)),
                                              f"operation {name!r} is not declared by the interface"))
            elif not modes[decision["call_mode"]] <= modes[operation["call_mode"]]:
                errors.append(ValidationIssue(_json_path(path + ("call_mode",)),
                                              f"call mode exceeds operation {name!r} ({operation['call_mode']})"))
        for field in ("observe", "response"):
            if field in decision:
                errors.extend(self.computation(decision[field], interface, path + (field,)))
        return errors

    def check_Task(self, spec):
        interface = self.interface_for_task(spec)
        if interface is None:
            return []
        errors = []
        for name, decision in spec["decisions"].items():
            errors.extend(self.decision(decision, interface, ("spec", "decisions", name)))
        for field in ("context", "score", "reward", "stop"):
            if field in spec:
                errors.extend(self.computation(spec[field], interface, ("spec", field)))
        for index, name in enumerate(spec.get("reward", {}).get("recipients", [])):
            if name not in spec["decisions"]:
                errors.append(ValidationIssue(_json_path(("spec", "reward", "recipients", index)),
                                              f"unknown decision {name!r}"))
        return errors

    def check_EnvironmentInterface(self, spec):
        """Check the statically declared shape of native callback references."""
        errors = []
        events = spec["events"]
        for event_name, declaration in events.items():
            references = declaration.get("source_references", [])
            seen_fields = set()
            seen_native_fields = set()
            for index, reference in enumerate(references):
                path = ("spec", "events", event_name, "source_references", index)
                if reference["message_ids_field"] == reference["source_ids_field"]:
                    errors.append(ValidationIssue(_json_path(path),
                                                  "message_ids_field and source_ids_field must be distinct"))
                output_field = reference["message_ids_field"]
                if output_field in seen_fields:
                    errors.append(ValidationIssue(_json_path(path + ("message_ids_field",)),
                                                  "message_ids_field must be distinct within an Event"))
                seen_fields.add(output_field)
                native_field = reference["source_ids_field"]
                if native_field in seen_native_fields:
                    errors.append(ValidationIssue(_json_path(path + ("source_ids_field",)),
                                                  "source_ids_field must be distinct within an Event"))
                seen_native_fields.add(native_field)
                source_event = events.get(reference["source_event"])
                if source_event is None:
                    errors.append(ValidationIssue(_json_path(path + ("source_event",)),
                                                  f"unknown source event {reference['source_event']!r}"))
                    continue
                output_schema = declaration["schema"]
                output_properties = output_schema.get("properties", {}) if isinstance(output_schema, dict) else {}
                if (reference["source_ids_field"] in output_properties
                        or output_field not in output_properties):
                    errors.append(ValidationIssue(_json_path(path + ("message_ids_field",)),
                                                  "public Event schema must declare message_ids_field and omit source_ids_field"))
                else:
                    schema = output_properties[output_field]
                    item_schema = schema.get("items", {}) if isinstance(schema, dict) else {}
                    if (not isinstance(schema, dict) or schema.get("type") != "array"
                            or not isinstance(item_schema, dict) or item_schema.get("type") != "string"
                            or output_field not in output_schema.get("required", [])):
                        errors.append(ValidationIssue(_json_path(path + ("message_ids_field",)),
                                                      "message_ids_field must be a required array of strings in the public Event schema"))
                source_schema = source_event["schema"]
                identity_schema = (source_schema.get("properties", {}).get(reference["identity_field"])
                                   if isinstance(source_schema, dict) else None)
                if (not isinstance(identity_schema, dict) or identity_schema.get("type") != "string"
                        or reference["identity_field"] not in source_schema.get("required", [])):
                    errors.append(ValidationIssue(_json_path(path + ("identity_field",)),
                                                  "identity_field must be a required string in source_event's schema"))
            if seen_fields & seen_native_fields:
                errors.append(ValidationIssue(_json_path(("spec", "events", event_name, "source_references")),
                                              "public and native source reference fields must be distinct"))
        return errors

    def check_TaskInstance(self, spec):
        task = self.lookup(spec["task"], ("Task",))
        if task is None:
            return []
        task = task["spec"]
        interface = self.interface_for_task(task)
        errors = self.value(spec["parameters"], task["parameters"], ("spec", "parameters"),
                            spec["task"] + "#$.spec.parameters", "TaskInstance parameters")
        if interface is None:
            return errors
        background = spec["background"]
        for index, call in enumerate(background["prepare"]):
            path = ("spec", "background", "prepare", index)
            operation = interface["operations"].get(call["operation"])
            if operation is None:
                errors.append(ValidationIssue(_json_path(path + ("operation",)), "unknown preparation operation"))
            elif operation["call_mode"] == "on_request":
                errors.append(ValidationIssue(_json_path(path + ("operation",)),
                                              "preparation requires a proactive operation"))
            else:
                errors.extend(self.value(call["arguments"], operation["arguments_schema"], path + ("arguments",),
                                         task["environment_interface"] + "#$.spec.operations." + call["operation"]
                                         + ".arguments_schema", "preparation arguments"))
        for index, check in enumerate(background["checks"]):
            errors.extend(self.computation(check, interface, ("spec", "background", "checks", index)))
        for name, program in background["programs"].items():
            path = ("spec", "background", "programs", name)
            errors.extend(self.decision(program["decision"], interface, path + ("decision",)))
            errors.extend(self.computation(program["context"], interface, path + ("context",)))
        return errors

    def check_Candidate(self, spec):
        errors, tasks = [], set()
        for index, implementation in enumerate(spec["implementations"]):
            path = ("spec", "implementations", index)
            reference = implementation["task"]
            if reference in tasks:
                errors.append(ValidationIssue(_json_path(path + ("task",)), "Task has more than one implementation"))
            tasks.add(reference)
            target = self.lookup(reference, ("Task",))
            if target is None:
                continue
            task = target["spec"]
            coverage = Counter()
            for name, binding in implementation["bindings"].items():
                binding_path = path + ("bindings", name)
                decisions = [binding["decision"]] if binding["kind"] == "value" else binding["decisions"]
                groups = set()
                for decision_index, decision_name in enumerate(decisions):
                    item_path = binding_path + (("decision",) if binding["kind"] == "value"
                                                else ("decisions", decision_index))
                    if decision_name not in task["decisions"]:
                        errors.append(ValidationIssue(_json_path(item_path), f"unknown decision {decision_name!r}"))
                        continue
                    coverage[decision_name] += 1
                    if coverage[decision_name] > 1:
                        errors.append(ValidationIssue(_json_path(item_path),
                                                      f"decision {decision_name!r} is covered more than once"))
                    decision = task["decisions"][decision_name]
                    groups.add(decision.get("information_group", decision_name))
                    if binding["kind"] == "value":
                        errors.extend(self.value_binding(binding, decision, task, binding_path, reference))
                if binding["kind"] == "program" and len(groups) > 1:
                    errors.append(ValidationIssue(_json_path(binding_path + ("decisions",)),
                                                  "ProgramBinding decisions must share one information_group"))
            missing = sorted(set(task["decisions"]) - coverage.keys())
            if missing:
                errors.append(ValidationIssue(_json_path(path + ("bindings",)),
                                              "uncovered Task decisions: " + ", ".join(missing)))
        return errors

    def value_binding(self, binding, decision, task, path, task_reference):
        errors = self.value(binding["value"], decision["value_schema"], path + ("value",),
                            task_reference + "#$.spec.decisions." + binding["decision"] + ".value_schema",
                            "fixed Candidate value")
        invoke = binding["invoke"]
        required_mode = "proactive" if invoke["when"] == "on_start" else "on_request"
        if decision["call_mode"] not in (required_mode, "both"):
            errors.append(ValidationIssue(_json_path(path + ("invoke", "when")),
                                          f"invocation requires decision call mode {required_mode}"))
        if invoke["when"] == "on_start":
            operations = [invoke["operation"]]
            if invoke["operation"] not in decision["operations"]:
                errors.append(ValidationIssue(_json_path(path + ("invoke", "operation")),
                                              "operation is outside the decision's allowed operations"))
                operations = []
        else:
            operations = decision["operations"]
        # Without a map the submitted constant is the operation's arguments.
        # A map or arguments_scope is a function and is never run here.
        interface = self.interface_for_task(task)
        if "map" not in decision and interface:
            for name in operations:
                operation = interface["operations"].get(name)
                if operation:
                    errors.extend(self.value(binding["value"], operation["arguments_schema"], path + ("value",),
                                             task["environment_interface"] + "#$.spec.operations." + name
                                             + ".arguments_schema", f"operation {name!r} arguments"))
        return errors

    def check_Evaluation(self, spec):
        errors, instances = [], set()
        for reference in spec["instances"]:
            target = self.lookup(reference, ("TaskInstance", "TaskSuite"))
            if target:
                instances.update([reference] if target["kind"] == "TaskInstance" else target["spec"]["instances"])
        for index, assignment in enumerate(spec["assignments"]):
            path = ("spec", "assignments", index)
            name = assignment["participant"]
            if name not in spec["participants"]:
                errors.append(ValidationIssue(_json_path(path + ("participant",)), "unknown Evaluation participant"))
            participant = self.lookup(spec["participants"].get(name), ("Candidate", "CandidateGenerator"))
            for offset, reference in enumerate(assignment["instances"]):
                location = _json_path(path + ("instances", offset))
                if reference not in instances:
                    errors.append(ValidationIssue(location, "TaskInstance is outside Evaluation.instances"))
                instance = self.lookup(reference, ("TaskInstance",))
                if participant and participant["kind"] == "Candidate" and instance:
                    supported = {item["task"] for item in participant["spec"]["implementations"]}
                    if instance["spec"]["task"] not in supported:
                        errors.append(ValidationIssue(location, f"participant {name!r} has no implementation "
                                                      "for this TaskInstance's Task"))
        for name, grant in spec["trials"].items():
            path = ("spec", "trials", name)
            participant = self.lookup(spec["participants"].get(name), ("Candidate", "CandidateGenerator"))
            if name not in spec["participants"] or participant and participant["kind"] != "CandidateGenerator":
                errors.append(ValidationIssue(_json_path(path), "trial grant requires a CandidateGenerator participant"))
            for index, reference in enumerate(grant["instances"]):
                if reference not in instances:
                    errors.append(ValidationIssue(_json_path(path + ("instances", index)),
                                                  "trial TaskInstance is outside Evaluation.instances"))
        for index, limit in enumerate(spec["budget"]["limits"]):
            if "participant" in limit and limit["participant"] not in spec["participants"]:
                errors.append(ValidationIssue(_json_path(("spec", "budget", "limits", index, "participant")),
                                              "unknown Evaluation participant"))
        return errors

    def check_RuntimeSettings(self, spec):
        errors = []
        for name, settings in spec["participants"].items():
            for role, backend in settings.items():
                if backend not in spec["backends"]:
                    errors.append(ValidationIssue(_json_path(("spec", "participants", name, role)),
                                                  f"backend {backend!r} is not declared in RuntimeSettings.backends"))
        return errors
