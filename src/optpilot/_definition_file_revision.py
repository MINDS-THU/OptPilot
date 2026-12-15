"""Edit only direct, immutable resources inside a definition save transaction."""

from __future__ import annotations

import re

from .definition_resources import _safe_parts, store_directory, store_file, verify_resource

_FILE = re.compile(r"blob:sha256:[0-9a-f]{64}")
_DIRECTORY = re.compile(r"directory:sha256:[0-9a-f]{64}")
_EDIT_KEYS = {"resource", "path", "expectedBlob", "text"}
_FILE_LIMIT = 262144
_TOTAL_LIMIT = 1048576
_CONTROLS = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DefinitionFileRevisionError(ValueError):
    """Stable failure category for snapshot editors."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _check_text(data: bytes) -> None:
    # Apply the same UTF-8 and control-character rules as the text preview.
    if len(data) > _FILE_LIMIT:
        raise DefinitionFileRevisionError("too_large", "A file exceeds the text editing limit.")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DefinitionFileRevisionError("binary", "Only UTF-8 files can be edited.") from error
    if _CONTROLS.search(data):
        raise DefinitionFileRevisionError("binary", "Only text files can be edited.")


def prepare_edits(summary: str, edits: list[dict]) -> dict[str, dict[str, tuple[str, bytes]]]:
    """Validate and detach user input before acquiring the ledger write lock."""
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 4000:
        raise DefinitionFileRevisionError("invalid", "A nonblank summary of at most 4000 characters is required.")
    if not isinstance(edits, list) or not edits:
        raise DefinitionFileRevisionError("invalid", "Expected a nonempty list of file edits.")
    if len(edits) > 32:
        raise DefinitionFileRevisionError("too_large", "A revision can edit at most 32 files.")
    changes = {}
    total = 0
    try:
        summary.encode("utf-8")
        for edit in edits:
            if (not isinstance(edit, dict) or set(edit) != _EDIT_KEYS
                    or not all(isinstance(value, str) for value in edit.values())):
                raise DefinitionFileRevisionError("invalid", "Invalid file edit fields.")
            ref, path, expected = edit["resource"], edit["path"], edit["expectedBlob"]
            if not _FILE.fullmatch(expected):
                raise DefinitionFileRevisionError("invalid", "Expected a fixed file identity.")
            if _DIRECTORY.fullmatch(ref):
                try:
                    _safe_parts(path)
                except ValueError as error:
                    raise DefinitionFileRevisionError("invalid", "Expected a relative file path.") from error
            elif not _FILE.fullmatch(ref) or path:
                raise DefinitionFileRevisionError("invalid", "A direct file requires a fixed ID and an empty path.")
            group = changes.setdefault(ref, {})
            if path in group:
                raise DefinitionFileRevisionError("invalid", "Duplicate edit for a snapshot file.")
            data = edit["text"].encode("utf-8")
            _check_text(data)
            total += len(data)
            if total > _TOTAL_LIMIT:
                raise DefinitionFileRevisionError("too_large", "Combined edits exceed one MiB.")
            group[path] = (expected, data)
    except UnicodeEncodeError as error:
        raise DefinitionFileRevisionError("invalid", "Revision text must be UTF-8 encodable.") from error
    return changes


def _replace_blob(db, original: str, expected: str, data: bytes) -> str:
    if original != expected:
        raise DefinitionFileRevisionError("stale", "The expected blob does not match this snapshot file.")
    previous = verify_resource(db, {"class": "File", "ref": original})
    _check_text(previous)
    if data == previous:
        raise DefinitionFileRevisionError("unchanged", "The replacement is identical to the original file.")
    return store_file(db, data)["ref"]


def revise_resources(db, document: dict, changes: dict) -> None:
    """Rewrite a detached document, never a path on the author's filesystem."""
    from ._definition_semantics import iter_resource_references

    # Capture original identities first, so A -> B and B -> C never cascade.
    roots = {}
    for _, resource in iter_resource_references(document):
        roots.setdefault(resource["ref"], []).append(resource)
    if changes.keys() - roots.keys():
        raise DefinitionFileRevisionError("stale", "The base definition does not directly reference this resource.")
    for ref, edits in changes.items():
        resource = roots[ref][0]
        if resource["class"] == "File":
            replacement = _replace_blob(db, ref, *edits[""])
        else:
            manifest = verify_resource(db, resource)
            files = {entry["path"]: entry for entry in manifest["entries"] if entry["kind"] == "file"}
            for path, edit in edits.items():
                if path not in files:
                    raise DefinitionFileRevisionError("stale", "The snapshot does not contain this file.")
                entry = files[path]
                entry["blob"] = _replace_blob(db, entry["blob"], *edit)
            replacement = store_directory(db, manifest)["ref"]
        for occurrence in roots[ref]:
            occurrence["ref"] = replacement
