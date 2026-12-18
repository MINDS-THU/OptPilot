"""Offline validation of the versioned abstraction's declared definitions.

Successful validation checks document shape and embedded JSON Schemas. It does
not resolve artifact references, compare related objects, register a version,
or establish that a definition can execute on an available runtime.
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import urldefrag, urljoin, urlsplit

from ._content_identity import canonical_json_bytes
from .schema_validation import (
    SCHEMA_PACKAGE,
    ValidationIssue,
    ValidationResult,
    _json_path,
    _load_schema_documents,
)


DEFINITION_SCHEMA = "https://optpilot.io/schemas/definition-v1.schema.json"
DEFINITION_KINDS = (
    "EnvironmentInterface",
    "Environment",
    "Task",
    "TaskInstance",
    "Candidate",
    "CandidateGenerator",
    "TaskSuite",
    "Evaluation",
)
# RuntimeSettings is validated independently and is not a saved definition.
DOCUMENT_KINDS = DEFINITION_KINDS + ("RuntimeSettings",)
_COMMON_SCHEMA = "https://optpilot.io/schemas/abstraction-common-v1.schema.json"
_JSON_SCHEMA = "https://json-schema.org/draft/2020-12/schema"
_MAX_CACHED_DECLARATION_BYTES = 64 * 1024


def definition_capabilities() -> dict[str, Any]:
    """Describe implemented contract support independently of package version.

    Capabilities are a positive list. Local execution is a separate bounded
    deployment API with explicit trust. Every call returns fresh JSON data.
    """
    return {
        "format": "optpilot.contract-capabilities.v1",
        "definition_schema": DEFINITION_SCHEMA,
        "definition_kinds": list(DEFINITION_KINDS),
        "configuration_kinds": ["RuntimeSettings"],
        "capabilities": [
            "definition.validate", "definition.validate_links", "definition.save", "definition.create", "definition.read", "definition.page",
            "definition.relations.page", "definition.graph.page",
            "resource.freeze", "resource.read", "resource.materialize",
            "definition.bundle.export", "definition.bundle.inspect", "definition.bundle.import",
            "definition.convert_candidate.preview", "definition.convert_candidate.apply",
            "runtime_settings.validate", "evaluation.preflight", "evaluation.page", "evaluation.report",
            "evaluation.requests",
            "evaluation.activity.page", "evaluation.activity.detail", "evaluation.activity.measurement.page",
            "evaluation.search.overview", "evaluation.search.page", "evaluation.search.detail",
            "evaluation.shared.page", "evaluation.shared.preflight",
            "evaluation.local", "evaluation.local.shared",
        ],
    }


def detect_document_format(raw: Any) -> Literal["definition-v1", "experiment-legacy"]:
    """Select an explicitly marked format, or validate an unmarked legacy file.

    A supported ``$schema`` marker selects definition-v1; callers must still
    validate its contents with :func:`validate_definition_document`. A missing
    marker selects legacy only when the existing experiment schema accepts the
    document, including its historically unrestricted string ``apiVersion``.
    Unknown markers always fail and never fall back to legacy interpretation.
    """
    errors = list(_json_errors(raw))
    if errors:
        _raise_errors(errors, "<document>")
    if not isinstance(raw, dict):
        _raise_errors([ValidationIssue("$", "document must be a JSON object")], "<document>")
    if "$schema" in raw:
        if raw["$schema"] != DEFINITION_SCHEMA:
            _raise_errors([_schema_marker_issue(raw["$schema"])], "<document>")
        return "definition-v1"
    errors = _validation_errors(_validator("experiment.schema.json"), raw)
    if errors:
        _raise_errors(errors, "<document>")
    return "experiment-legacy"


def validate_definition_document(raw: Any) -> ValidationResult:
    """Validate a definition-v1 or RuntimeSettings envelope, entirely offline.

    Embedded schemas use JSON Schema draft 2020-12. Local references and
    resources declared inside that schema are checked; external references
    are deferred and never retrieved. Business JSON values are not
    interpreted as schemas. This is a declaration check, not a cross-object
    compatibility check or execution preflight.
    """
    errors = list(_json_errors(raw))
    if errors:
        return ValidationResult(valid=False, errors=errors)
    if not isinstance(raw, dict):
        return ValidationResult(False, [ValidationIssue("$", "document must be a JSON object")])
    if "$schema" not in raw:
        return ValidationResult(False, [ValidationIssue("$.$schema", f"required marker is {DEFINITION_SCHEMA!r}")])
    if raw["$schema"] != DEFINITION_SCHEMA:
        return ValidationResult(False, [_schema_marker_issue(raw["$schema"])])
    try:
        errors = _validation_errors(_validator("definition-v1.schema.json", embedded_schemas=True), raw)
    except RecursionError:
        errors = [ValidationIssue("$", "document nesting exceeds the validation limit")]
    return ValidationResult(valid=not errors, errors=errors)


@lru_cache(maxsize=128)
def _stored_declaration_errors(encoded: bytes) -> tuple[tuple[str, str, str], ...]:
    errors = validate_definition_document(json.loads(encoded)).errors
    return tuple((issue.path, issue.message, issue.schema_path) for issue in errors)


def _validate_stored_declaration(document: dict) -> ValidationResult:
    """Reuse a pure schema check for the exact canonical bytes read from storage."""
    encoded = canonical_json_bytes(document)
    if len(encoded) > _MAX_CACHED_DECLARATION_BYTES:
        return validate_definition_document(document)
    errors = _stored_declaration_errors(encoded)
    return ValidationResult(not errors, [ValidationIssue(*issue) for issue in errors])


def _require_stored_declaration(document: dict, *, config_path: str) -> None:
    result = _validate_stored_declaration(document)
    if not result.valid:
        _raise_errors(result.errors, config_path)


def require_definition_document(raw: Any, *, config_path: str | Path = "<definition>") -> None:
    """Raise a path-qualified ValueError when the declaration is invalid."""
    result = validate_definition_document(raw)
    if not result.valid:
        _raise_errors(result.errors, str(config_path))


def _schema_marker_issue(value: Any) -> ValidationIssue:
    return ValidationIssue("$.$schema", f"unsupported schema marker {value!r}; expected {DEFINITION_SCHEMA!r}")


def _raise_errors(errors: list[ValidationIssue], location: str) -> None:
    message = "; ".join(f"{issue.path}: {issue.message}" for issue in errors[:8])
    if len(errors) > 8:
        message += f"; and {len(errors) - 8} more"
    raise ValueError(f"{location} failed schema validation: {message}")


def _json_errors(raw: Any) -> Iterator[ValidationIssue]:
    """Reject YAML/Python-only values before handing data to jsonschema."""
    ancestors: set[int] = set()
    pending = [(raw, (), False)]
    while pending:
        value, path, leaving = pending.pop()
        if leaving:
            ancestors.remove(id(value))
        elif value is None or isinstance(value, (str, bool, int)):
            continue
        elif isinstance(value, float):
            if not math.isfinite(value):
                yield ValidationIssue(_json_path(path), "number must be finite (NaN and infinity are not JSON)")
        elif isinstance(value, (dict, list)):
            if id(value) in ancestors:
                yield ValidationIssue(_json_path(path), "cyclic values are not JSON")
                continue
            ancestors.add(id(value))
            pending.append((value, path, True))
            if isinstance(value, dict):
                for key, child in reversed(list(value.items())):
                    if not isinstance(key, str):
                        yield ValidationIssue(_json_path(path), "JSON object keys must be strings")
                    else:
                        pending.append((child, path + (key,), False))
            else:
                pending.extend((child, path + (index,), False) for index, child in reversed(list(enumerate(value))))
        else:
            yield ValidationIssue(_json_path(path), f"{type(value).__name__} is not a JSON value")


def _deny_retrieval(uri: str):
    from referencing.exceptions import NoSuchResource

    raise NoSuchResource(ref=uri)


def _validator(schema_name: str, *, embedded_schemas: bool = False):
    from jsonschema import Draft202012Validator, validators
    from referencing import Registry, Resource

    documents = _load_schema_documents()
    if embedded_schemas:
        for name in ("definition-v1.schema.json", "abstraction-common-v1.schema.json"):
            documents[name] = json.loads(resources.files(SCHEMA_PACKAGE).joinpath(name).read_text(encoding="utf-8"))
    registry = Registry(retrieve=_deny_retrieval).with_resources(
        (f"https://optpilot.io/schemas/{name}", Resource.from_contents(document))
        for name, document in documents.items()
    )
    validator_class = Draft202012Validator
    if embedded_schemas:
        validator_class = validators.extend(Draft202012Validator, {"$ref": _validate_schema_reference})
    return validator_class(documents[schema_name], registry=registry)


def _validation_errors(validator, raw: Any) -> list[ValidationIssue]:
    errors = [
        ValidationIssue(_json_path(error.absolute_path), error.message, _json_path(error.absolute_schema_path))
        for error in validator.iter_errors(raw)
    ]
    return sorted(errors, key=lambda error: (error.path, error.schema_path, error.message))


def _validate_schema_reference(validator, reference, instance, schema):
    """Recognize schema declarations from trusted schema refs, not data keys."""
    from jsonschema import Draft202012Validator

    yield from Draft202012Validator.VALIDATORS["$ref"](validator, reference, instance, schema)
    if reference in (_COMMON_SCHEMA + "#/$defs/JSONSchema", "#/$defs/JSONSchema"):
        if isinstance(instance, (dict, bool)):
            yield from _embedded_schema_errors(instance)


def _embedded_schema_errors(schema):
    from jsonschema import Draft202012Validator, ValidationError
    from referencing import Registry
    from referencing.exceptions import Unresolvable
    from referencing.jsonschema import DRAFT202012

    # jsonschema combines the supplied registry with its bundled metaschemas.
    # An explicit failing retriever also prevents accidental remote retrieval.
    registry = Registry(retrieve=_deny_retrieval)
    meta = Draft202012Validator(
        Draft202012Validator.META_SCHEMA,
        registry=registry,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )
    root_errors = list(meta.iter_errors(schema))
    for error in root_errors:
        yield ValidationError("invalid JSON Schema: " + error.message, path=error.absolute_path)
    if root_errors:
        return
    declaration_errors = list(_schema_declaration_errors(schema))
    yield from declaration_errors
    if declaration_errors:
        return

    locations = list(_schema_locations(schema))
    bases = {id(node): base for node, _, base in locations}
    resource_uris = {base for node, path, base in locations if not path or isinstance(node, dict) and "$id" in node}
    resolver = registry.resolver_with_root(DRAFT202012.create_resource(schema))
    pending = [(schema, (), resolver, bases[id(schema)], False)]
    visited = set()
    while pending:
        node, path, resolver, base, referenced = pending.pop()
        # Declaration checking uses lexical resource scopes. The resolver's
        # dynamic scope can grow forever around valid recursive resource refs.
        key = (id(node), base)
        if key in visited:
            continue
        visited.add(key)
        if referenced:
            errors = list(meta.iter_errors(node))
            for error in errors:
                yield ValidationError("invalid referenced JSON Schema: " + error.message,
                                      path=path + tuple(error.absolute_path))
            if errors:
                continue
            declaration_errors = list(_schema_declaration_errors(node, path))
            yield from declaration_errors
            if declaration_errors:
                continue
        if isinstance(node, bool):
            continue
        for keyword in ("$ref", "$dynamicRef"):
            if keyword not in node:
                continue
            target_uri = urldefrag(urljoin(base, node[keyword]))[0]
            if target_uri not in resource_uris:
                # External reference availability belongs to later reference
                # resolution, not this declaration-only entry point.
                continue
            try:
                resolved = resolver.lookup(node[keyword])
            except Unresolvable:
                yield ValidationError(
                    f"local JSON Schema reference {node[keyword]!r} cannot be resolved",
                    path=path + (keyword,),
                )
            except (TypeError, ValueError) as error:
                yield ValidationError(f"invalid JSON Schema reference: {error}", path=path + (keyword,))
            else:
                target_base = bases.get(id(resolved.contents), target_uri)
                pending.append((resolved.contents, path + (keyword,), resolved.resolver, target_base, True))
        for child_path, child in _schema_children(node):
            child_resolver = resolver.in_subresource(DRAFT202012.create_resource(child))
            child_base = bases.get(id(child), base)
            pending.append((child, path + child_path, child_resolver, child_base, False))


def _schema_declaration_errors(schema, path: tuple = ()):
    from jsonschema import ValidationError

    pending = [(schema, path)]
    while pending:
        node, path = pending.pop()
        if isinstance(node, bool):
            continue
        if "$schema" in node and node["$schema"] not in (_JSON_SCHEMA, _JSON_SCHEMA + "#"):
            yield ValidationError(f"embedded JSON Schema must use {_JSON_SCHEMA!r}", path=path + ("$schema",))
        for keyword in ("$id", "$ref", "$dynamicRef"):
            if keyword not in node:
                continue
            uri = node[keyword]
            try:
                urlsplit(uri)
                if re.search(r"[\s\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", uri):
                    raise ValueError("whitespace, control characters, or malformed percent escape")
            except ValueError as error:
                yield ValidationError(f"invalid URI reference: {error}", path=path + (keyword,))
        pending.extend((child, path + child_path) for child_path, child in _schema_children(node))


def _schema_locations(schema):
    pending = [(schema, (), "")]
    while pending:
        node, path, base = pending.pop()
        if isinstance(node, dict):
            base = urldefrag(urljoin(base, node.get("$id", "")))[0]
        yield node, path, base
        if isinstance(node, dict):
            pending.extend((child, path + child_path, base) for child_path, child in _schema_children(node))


def _schema_children(schema: dict) -> Iterator[tuple[tuple, Any]]:
    """Walk schema positions only; defaults, examples, enum and const are data."""
    for keyword in ("$defs", "definitions", "properties", "patternProperties", "dependentSchemas"):
        for name, child in schema.get(keyword, {}).items():
            yield (keyword, name), child
    for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for index, child in enumerate(schema.get(keyword, [])):
            yield (keyword, index), child
    for keyword in (
        "additionalProperties", "unevaluatedProperties", "propertyNames", "contains", "items",
        "unevaluatedItems", "if", "then", "else", "not", "contentSchema",
    ):
        if keyword in schema:
            yield (keyword,), schema[keyword]
