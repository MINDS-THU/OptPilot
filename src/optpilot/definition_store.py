"""Author-side storage of fixed abstraction definitions in the experiment ledger.

Saving validates declared dependencies and fixed resources, without starting
programs or contacting systems. Runtime access policy is enforced separately
by the execution service; this module is an author API for the local store.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ._content_identity import request_digest
from ._definition_file_revision import DefinitionFileRevisionError, prepare_edits, revise_resources
from ._experiment_store import (
    DEFINITION_RECORD_FORMAT,
    database,
    encode,
    now,
    persist_version,
    read_database,
    transaction,
)
from .definition_validation import (
    DEFINITION_KINDS, _require_stored_declaration, _validate_stored_declaration, require_definition_document,
)

_VERSION = re.compile(r"v-[0-9a-f]{64}\Z")
_RECORD_KEYS = {"format", "id", "name", "kind", "document", "dependencies"}
_LEGACY_CONVERSION_FORMAT = "optpilot.legacy-parameter-candidate.v1"


def _text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a nonempty string.")
    return value


def _read_record(db, ref):
    """Check the content identity before interpreting a saved definition."""
    if not isinstance(ref, str) or _VERSION.fullmatch(ref) is None:
        raise ValueError(f"Expected a fixed definition version ID, got {ref!r}.")
    row = db.execute("SELECT * FROM versions WHERE id=?", (ref,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown definition version {ref!r}.")
    try:
        record = json.loads(row["spec"])
        if not isinstance(record, dict) or record.get("format") != DEFINITION_RECORD_FORMAT:
            raise ValueError("The referenced version is not a definition-v1 record.")
        if set(record) - {"legacy_conversion"} != _RECORD_KEYS:
            raise ValueError("The definition record has unknown or missing fields.")
        if encode(record) != row["spec"] or "v-" + request_digest(record) != ref:
            raise ValueError("The definition version failed its content integrity check.")
        _text(record["id"], "artifact_id")
        _text(record["name"], "name")
        if row["artifact"] != record["id"] or type(row["revision"]) is not int or row["revision"] < 1:
            raise ValueError("The definition version metadata is inconsistent.")
        _require_stored_declaration(record["document"], config_path=ref)
        if record["kind"] not in DEFINITION_KINDS or record["kind"] != record["document"]["kind"]:
            raise ValueError("The saved kind does not match the definition document.")
        if "legacy_conversion" in record:
            _validate_conversion_provenance(record)
        from ._definition_semantics import iter_version_references

        dependencies = sorted({item[1] for item in iter_version_references(record["document"])})
        if record["dependencies"] != dependencies:
            raise ValueError("The saved dependency index does not match the definition.")
    except (TypeError, KeyError, UnicodeError) as error:
        raise ValueError(f"Malformed definition version {ref!r}: {error}") from error
    return row, record


def _validate_conversion_provenance(record):
    provenance = record["legacy_conversion"]
    if (
        not isinstance(provenance, dict)
        or set(provenance) != {"format", "legacy_task", "legacy_candidate"}
        or provenance["format"] != _LEGACY_CONVERSION_FORMAT
        or any(
            not isinstance(provenance[key], str) or _VERSION.fullmatch(provenance[key]) is None
            for key in ("legacy_task", "legacy_candidate")
        )
        or provenance["legacy_task"] == provenance["legacy_candidate"]
        or record["kind"] != "Candidate"
    ):
        raise ValueError("Invalid legacy conversion provenance.")
    implementations = record["document"]["spec"]["implementations"]
    if len(implementations) == 1:
        bindings = list(implementations[0]["bindings"].values())
        if len(bindings) == 1 and bindings[0]["kind"] == "value" and bindings[0]["invoke"]["when"] == "on_start":
            return
    raise ValueError("Legacy parameter conversion requires one fixed value binding invoked on start.")


def _validate_links(db, document):
    from ._definition_semantics import validate_definition_links
    from .definition_resources import verify_resource

    result = validate_definition_links(
        document,
        resolve_version=lambda ref: _read_record(db, ref)[1]["document"],
        resolve_resource=lambda resource: verify_resource(db, resource),
        _validate_declaration=_validate_stored_declaration,
    )
    if not result.valid:
        message = "; ".join(f"{issue.path}: {issue.message}" for issue in result.errors[:8])
        if len(result.errors) > 8:
            message += f"; and {len(result.errors) - 8} more"
        raise ValueError(f"Definition dependencies are invalid: {message}")


def _info(row, record):
    return {
        "ref": row["id"],
        "artifact_id": record["id"],
        "name": record["name"],
        "kind": record["kind"],
        "revision": row["revision"],
        "dependencies": record["dependencies"],
    }


def _definition_record(document, artifact_id, name, *, legacy_conversion=None):
    require_definition_document(document)
    if document["kind"] not in DEFINITION_KINDS:
        raise ValueError("RuntimeSettings is launch configuration, not a saved definition.")
    artifact_id = _text(artifact_id, "artifact_id")
    name = artifact_id if name is None else _text(name, "name")
    # Detach from caller-owned dictionaries before validation and hashing.
    document = json.loads(encode(document))
    from ._definition_semantics import iter_version_references

    record = {
        "format": DEFINITION_RECORD_FORMAT,
        "id": artifact_id,
        "name": name,
        "kind": document["kind"],
        "document": document,
        "dependencies": sorted({item[1] for item in iter_version_references(document)}),
    }
    if legacy_conversion is not None:
        record["legacy_conversion"] = legacy_conversion
        _validate_conversion_provenance(record)
    return record


def _validate_artifact_id(db, record):
    for row in db.execute("SELECT spec FROM versions WHERE artifact=?", (record["id"],)):
        previous = json.loads(row["spec"])
        if previous.get("format") != DEFINITION_RECORD_FORMAT or previous.get("kind") != record["kind"]:
            raise ValueError("artifact_id is already used by a different format or definition kind.")


class _DerivationConflict(ValueError):
    """Existing content has incompatible, immutable provenance."""


def _save_definition_record(db, record, *, base_version=None, summary=""):
    ref = "v-" + request_digest(record)
    _validate_artifact_id(db, record)
    _validate_links(db, record["document"])
    if base_version is not None:
        _, base = _read_record(db, base_version)
        if base["id"] != record["id"] or base["kind"] != record["kind"]:
            raise ValueError("The base version must have the same artifact_id and definition kind.")
    existing = db.execute("SELECT spec FROM versions WHERE id=?", (ref,)).fetchone()
    if existing is not None and existing["spec"] != encode(record):
        raise ValueError("The saved version has conflicting contents.")
    persist_version(db, record)
    if base_version is not None and base_version != ref:
        derivation = db.execute("SELECT * FROM version_derivations WHERE version=?", (ref,)).fetchone()
        if derivation is None:
            if existing is not None:
                raise _DerivationConflict("An existing version cannot acquire a new derivation. Its provenance is fixed.")
            db.execute(
                "INSERT INTO version_derivations(version,base,summary,created) VALUES (?,?,?,?)",
                (ref, base_version, summary, now()),
            )
        elif derivation["base"] != base_version or derivation["summary"] != summary:
            raise _DerivationConflict("This version already has a different recorded derivation.")
    return _info(*_read_record(db, ref))


class DefinitionCreationConflict(ValueError):
    """An artifact already exists with contents other than this first version."""


def create_definition(
    store: str | Path,
    document: dict,
    *,
    artifact_id: str,
    name: str | None = None,
) -> dict:
    """Atomically create a new artifact, or return its identical first version.

    A retry can return that first version even after later revisions exist.
    Different contents for an existing artifact must use an explicit derived
    save. The identity decision and dependency checks share the write
    transaction, so concurrent callers cannot create unrelated first versions.
    This author operation never executes source or contacts a backend.
    """
    record = _definition_record(document, artifact_id, name)
    ref = "v-" + request_digest(record)
    with database(store) as db, transaction(db):
        if db.execute("SELECT 1 FROM versions WHERE artifact=? LIMIT 1", (artifact_id,)).fetchone():
            existing = db.execute("SELECT * FROM versions WHERE id=? AND artifact=?", (ref, artifact_id)).fetchone()
            if (existing is None or existing["revision"] != 1
                    or db.execute("SELECT 1 FROM version_derivations WHERE version=?", (ref,)).fetchone()):
                raise DefinitionCreationConflict("An artifact already exists with this identifier. Choose a new identifier or derive a saved version.")
            row, saved = _read_record(db, ref)
            if saved != record:
                raise ValueError("The saved first version has conflicting contents.")
            _validate_links(db, saved["document"])
            return _info(row, saved)
        return _save_definition_record(db, record)


def register_definition(
    store: str | Path,
    document: dict,
    *,
    artifact_id: str,
    name: str | None = None,
    base_version: str | None = None,
    summary: str = "",
) -> dict:
    """Save one fully resolved definition and return its fixed version metadata.

    Typed references must already be saved IDs; local paths and author aliases
    are not silently resolved. Freeze resources first. Repeating the same save
    returns the existing version. A derivation must keep its artifact and kind;
    it cannot rewrite a previously recorded derivation.
    """
    if not isinstance(summary, str):
        raise ValueError("summary must be a string.")
    record = _definition_record(document, artifact_id, name)
    with database(store) as db, transaction(db):
        return _save_definition_record(db, record, base_version=base_version, summary=summary)


def save_definition_file_revision(
    store: str | Path, *, base_ref: str, summary: str, edits: list[dict],
) -> dict:
    """Derive one fixed version by replacing existing snapshot text files.

    Each edit contains a directly referenced resource ID, its relative path
    (empty for a standalone File), expectedBlob and replacement text. The
    selected base may be historical. Repeating the same save returns the
    original revision and never changes its provenance or any dependents.
    """
    if not isinstance(base_ref, str) or not _VERSION.fullmatch(base_ref):
        raise DefinitionFileRevisionError("invalid", "Expected a fixed base version ID.")
    changes = prepare_edits(summary, edits)
    if not (Path(store) / "experiments.sqlite3").is_file():
        raise DefinitionFileRevisionError("stale", "The base definition is unavailable.")
    with database(store) as db, transaction(db):
        try:
            _, record = _read_record(db, base_ref)
            _validate_links(db, record["document"])
        except ValueError as error:
            raise DefinitionFileRevisionError("stale", "The base definition could not be verified.") from error
        revise_resources(db, record["document"], changes)
        try:
            return _save_definition_record(db, record, base_version=base_ref, summary=summary)
        except _DerivationConflict as error:
            raise DefinitionFileRevisionError("conflict", str(error)) from error


def read_definition(store: str | Path, ref: str, *, expected_kind: str | None = None) -> dict:
    """Read a definition and verify its fixed content, dependencies and resources."""
    if expected_kind is not None and expected_kind not in DEFINITION_KINDS:
        raise ValueError(f"Unknown definition kind {expected_kind!r}.")
    with database(store) as db:
        db.execute("BEGIN")
        row, record = _read_record(db, ref)
        if expected_kind is not None and record["kind"] != expected_kind:
            raise ValueError(f"Expected {expected_kind}, found {record['kind']} at {ref!r}.")
        _validate_links(db, record["document"])
        result = {"version": _info(row, record), "document": record["document"]}
        if "legacy_conversion" in record:
            result["legacy_conversion"] = record["legacy_conversion"]
        derivation = db.execute("SELECT * FROM version_derivations WHERE version=?", (ref,)).fetchone()
        if derivation is not None:
            result["derivation"] = {
                "base": derivation["base"], "summary": derivation["summary"], "created_at": derivation["created"]
            }
        return result


def definition_dependency_inventory(store: str | Path, roots: list[str] | tuple[str, ...]) -> dict:
    """List verified definition versions and resource IDs reachable from saved roots.

    The inventory follows declared dependencies and recorded base revisions in
    one snapshot. Its sorted lists contain fixed IDs and resource classes only.
    """
    if not isinstance(roots, (list, tuple)) or not roots or any(not isinstance(ref, str) for ref in roots):
        raise ValueError("Expected a nonempty list or tuple of definition version IDs.")
    roots = sorted(set(roots))
    with database(store) as db:
        db.execute("BEGIN")
        return _definition_dependency_inventory(db, roots)


def _definition_dependency_inventory(db, roots):
    from ._definition_semantics import iter_resource_references, iter_version_references
    from .definition_resources import verify_resource

    records, resources = {}, {}
    pending, visited = list(roots), set()

    def load(ref):
        if ref not in records:
            records[ref] = _read_record(db, ref)
        return records[ref]

    while pending:
        ref = pending.pop()
        if ref in visited:
            continue
        visited.add(ref)
        row, record = load(ref)
        for path, target, kinds in iter_version_references(record["document"]):
            _, dependency = load(target)
            if dependency["kind"] not in kinds:
                raise ValueError(f"{ref} {path}: expected {' or '.join(kinds)}, found {dependency['kind']}.")
            pending.append(target)
        base = db.execute("SELECT base FROM version_derivations WHERE version=?", (ref,)).fetchone()
        if base is not None:
            base_row, base_record = load(base["base"])
            if (base_record["id"] != record["id"] or base_record["kind"] != record["kind"]
                    or base_row["revision"] >= row["revision"]):
                raise ValueError(f"Definition {ref!r} has an inconsistent base revision.")
            pending.append(base["base"])
        for _, resource in iter_resource_references(record["document"]):
            identity, kind = resource["ref"], resource["class"]
            if resources.get(identity) == kind:
                continue
            verified = verify_resource(db, resource)
            resources[identity] = kind
            if kind == "Directory":
                for entry in verified["entries"]:
                    if entry["kind"] == "file":
                        resources[entry["blob"]] = "File"
    return {"roots": roots, "versions": sorted(visited),
            "resources": [{"class": kind, "ref": ref} for ref, kind in sorted(resources.items())]}


def definition_page(store: str | Path, *, kind: str | None = None, limit: int = 50, cursor: str | None = None) -> dict:
    """Page saved definition versions for the author graph.

    A cursor fixes the set of versions at the first page. Exact dependency
    edges and definition contents are available through read_definition().
    """
    return _page(store, kind, limit, cursor, graph=False)


def definition_graph_page(store: str | Path, *, limit: int = 100, cursor: str | None = None) -> dict:
    """Read a stable page of verified nodes and their exact outgoing references.

    Dependencies and revision lineage are distinct. No files, runtime settings,
    programs, preview manifests or inferred interface matches enter this graph.
    """
    return _page(store, None, limit, cursor, graph=True)


def _page(store, kind, limit, cursor, *, graph):
    from .evaluation_queries import _cursor, _decode, _INVALID_CURSOR, _limit, _projection, _scope

    _limit(limit, 500, "limit")
    # Desktop initializes the directory before the first definition is saved.
    # Reading the initial empty graph must not create a database.
    if graph and cursor is None and not (Path(store) / "experiments.sqlite3").exists():
        return {"definitions": [], "limit": limit, "has_more": False, "next_cursor": None}
    if kind is not None and kind not in DEFINITION_KINDS:
        raise ValueError(f"Unknown definition kind {kind!r}.")
    scope = _scope(store, "definition-graph" if graph else "definitions", None if kind is None else ("kind", kind))
    previous = _decode(cursor, scope)
    fields = ("ref", "artifact_id", "name", "kind", "revision", "base_ref")
    source = """
        SELECT v.rowid, v.id AS ref, v.artifact AS artifact_id, json_extract(v.spec,'$.name') AS name,
               json_extract(v.spec,'$.kind') AS kind, v.revision, d.base AS base_ref
          FROM versions v LEFT JOIN version_derivations d ON d.version=v.id
         WHERE json_extract(v.spec,'$.format')=?
    """
    parameters = [DEFINITION_RECORD_FORMAT]
    if kind is not None:
        source += " AND json_extract(v.spec,'$.kind')=?"
        parameters.append(kind)
    with (read_database(store) if graph else database(store)) as db:
        if not graph:
            db.execute("BEGIN")
        current = db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM ({source})", parameters).fetchone()[0]
        watermark = previous["watermark"] if previous else current
        bounds = "rowid<=?"
        page_parameters = [*parameters, watermark]
        if previous:
            for boundary in {watermark, previous["last"]}:
                if db.execute(f"SELECT 1 FROM ({source}) WHERE rowid=?", [*parameters, boundary]).fetchone() is None:
                    raise ValueError(_INVALID_CURSOR)
            bounds += " AND rowid<?"
            page_parameters.append(previous["last"])
        rows = db.execute(
            f"SELECT {_projection(fields, ('revision',))} FROM ({source}) WHERE {bounds} ORDER BY rowid DESC LIMIT ?",
            [*page_parameters, limit + 1],
        ).fetchall()
        if graph:
            nodes = []
            for row in rows[:limit]:
                if any(row[f"_large_{key}"] for key in fields if key != "revision"):
                    raise ValueError("Definition graph metadata exceeds the inspection limit.")
                saved, record = _read_record(db, row["ref"])
                base = row["base_ref"]
                if base is not None:
                    parent = db.execute("SELECT artifact,revision FROM versions WHERE id=?", (base,)).fetchone()
                    if not parent or parent["artifact"] != saved["artifact"] or parent["revision"] >= saved["revision"]:
                        raise ValueError("Invalid definition derivation in project graph.")
                nodes.append({**_info(saved, record), "base_ref": base})
            return {"definitions": nodes, "limit": limit, "has_more": len(rows) > limit,
                    "next_cursor": _cursor(scope, watermark, rows[limit - 1]["_rowid"]) if len(rows) > limit else None}
    has_more = len(rows) > limit
    rows = rows[:limit]
    versions = []
    for row in rows:
        item = {key: row[key] for key in fields}
        unavailable = [key for key in fields if key != "revision" and row[f"_large_{key}"]]
        if unavailable:
            item["metadata_unavailable"] = unavailable
        versions.append(item)
    return {"definitions": versions, "limit": limit, "has_more": has_more,
            "next_cursor": _cursor(scope, watermark, rows[-1]["_rowid"]) if has_more else None}


def validate_saved_definition(store: str | Path, document: dict):
    """Validate a document's complete fixed dependencies without saving it."""
    from ._definition_semantics import validate_definition_links
    from .definition_resources import verify_resource

    with database(store) as db:
        db.execute("BEGIN")
        return validate_definition_links(
            document,
            resolve_version=lambda ref: _read_record(db, ref)[1]["document"],
            resolve_resource=lambda resource: verify_resource(db, resource),
        )


def _validate_runtime_settings(db, runtime, evaluation):
    from ._definition_semantics import validate_runtime_links
    from .definition_resources import verify_resource
    from .schema_validation import ValidationIssue, ValidationResult

    try:
        document = _read_record(db, evaluation)[1]["document"]
    except ValueError as error:
        return None, ValidationResult(False, [ValidationIssue("$.evaluation", str(error))])
    result = validate_runtime_links(
        runtime, document,
        resolve_version=lambda ref: _read_record(db, ref)[1]["document"],
        resolve_resource=lambda resource: verify_resource(db, resource),
    )
    return document, result


def validate_runtime_settings(store: str | Path, runtime: dict, evaluation: str):
    """Check declared runtime links for a saved Evaluation using its ledger snapshot."""
    from .schema_validation import ValidationIssue, ValidationResult

    try:
        with read_database(store) as db:
            return _validate_runtime_settings(db, runtime, evaluation)[1]
    except FileNotFoundError as error:
        return ValidationResult(False, [ValidationIssue("$.evaluation", str(error))])
