"""Portable fixed definitions/resources; imports validate data without execution."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import zipfile
import zlib

from . import __version__
from ._content_identity import canonical_json_bytes
from ._definition_semantics import _document_nodes
from ._experiment_store import database, encode, transaction
from .definition_resources import _read_blob, store_directory, store_file
from .definition_store import _definition_dependency_inventory, _read_record, _validate_links


FORMAT = "optpilot.definition-bundle.v1"
MAX_MEMBERS = 10000
MAX_MEMBER_BYTES = 64 * 1024 * 1024
MAX_RECORD_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
_MEMBER = re.compile(r"resources/(?:blob|directory)-[0-9a-f]{64}\.bin\Z")
_VERSION = re.compile(r"v-[0-9a-f]{64}\Z")


def _json(data):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate JSON property in definition bundle.")
            value[key] = item
        return value

    def finite(value):
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("Nonfinite JSON number in definition bundle.")
        return value

    def constant(value):
        raise ValueError("Nonfinite JSON constant in definition bundle.")

    return json.loads(data, object_pairs_hook=unique, parse_float=finite, parse_constant=constant)


def _shape(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"Unexpected {label} fields in definition bundle.")


def _roots(roots):
    if (not isinstance(roots, (list, tuple)) or not roots
            or any(not isinstance(ref, str) or not _VERSION.fullmatch(ref) for ref in roots)):
        raise ValueError("Expected a nonempty list of fixed definition version IDs.")
    return sorted(set(roots))


def _credentials(document):
    for kind, value, _ in _document_nodes(document):
        if kind == "BackendBinding" and value["credentials"]:
            raise ValueError("Definition bundles do not support nonempty BackendBinding.credentials; "
                             "save a separate definition without credential bindings before export.")


def _resource_member(resource):
    kind, ref = resource["class"], resource["ref"]
    prefix = {"File": "blob", "Directory": "directory"}.get(kind)
    if (prefix is None or not isinstance(ref, str)
            or not re.fullmatch(prefix + r":sha256:[0-9a-f]{64}", ref)):
        raise ValueError("Invalid fixed resource identity in definition bundle.")
    return "resources/" + prefix + "-" + ref.rsplit(":", 1)[1] + ".bin"


def _snapshot(db, roots):
    inventory = _definition_dependency_inventory(db, roots)
    versions, derivations = [], []
    for ref in inventory["versions"]:
        row, record = _read_record(db, ref)
        _validate_links(db, record["document"])
        _credentials(record["document"])
        versions.append({"ref": ref, "revision": row["revision"], "record": record})
        derived = db.execute("SELECT base,summary,created FROM version_derivations WHERE version=?", (ref,)).fetchone()
        if derived is not None:
            derivations.append({"ref": ref, "base": derived["base"], "summary": derived["summary"], "created_at": derived["created"]})
    resources = [{**resource, "member": _resource_member(resource)} for resource in inventory["resources"]]
    return {"versions": versions, "derivations": derivations, "resources": resources}


def _summary(manifest, records):
    return {"format": FORMAT, "roots": manifest["roots"], "core_version": manifest["core_version"],
            "versions": len(records["versions"]), "resources": len(records["resources"]),
            "integrity_verified": True, "producer_authenticated": False, "executed": False,
            "scope": "fixed definitions and resources only"}


def export(store, roots, output):
    """Export the verified closure in one snapshot, refusing output replacement."""
    roots, output = _roots(roots), Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists: {output}")
    with database(store) as db:
        db.execute("BEGIN")
        records = _snapshot(db, roots)
        _records(records)
        manifest = {"format": FORMAT, "core_version": __version__, "roots": roots, "members": {}}
        with tempfile.TemporaryDirectory(prefix=".optpilot-definition-bundle-", dir=output.parent) as directory:
            pending = Path(directory) / "bundle.zip"
            pending.touch(mode=0o600)
            total = 0
            with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                def write(name, payload):
                    nonlocal total
                    total += len(payload)
                    limit = MAX_RECORD_BYTES if name == "records.json" else MAX_MEMBER_BYTES
                    if len(payload) > limit or total > MAX_TOTAL_BYTES or len(manifest["members"]) >= MAX_MEMBERS - 1:
                        raise ValueError("Definition bundle exceeds its size or member-count limit.")
                    archive.writestr(name, payload)
                    manifest["members"][name] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}

                write("records.json", canonical_json_bytes(records))
                for resource in records["resources"]:
                    size = db.execute("SELECT length(bytes) FROM blobs WHERE id=?", (resource["ref"],)).fetchone()
                    if size is None or size[0] > MAX_MEMBER_BYTES:
                        raise ValueError("Missing or oversized resource in definition bundle.")
                    write(resource["member"], _read_blob(db, resource["ref"]))
                payload = canonical_json_bytes(manifest)
                if len(payload) > MAX_RECORD_BYTES or total + len(payload) > MAX_TOTAL_BYTES:
                    raise ValueError("Definition bundle manifest exceeds its size limit.")
                archive.writestr("manifest.json", payload)
            os.link(pending, output)
    return {**_summary(manifest, records), "path": str(output)}


def _archive_members(archive):
    entries = archive.infolist()
    if len(entries) > MAX_MEMBERS or len({entry.filename for entry in entries}) != len(entries):
        raise ValueError("Duplicate or excessive ZIP members in definition bundle.")
    total = 0
    for entry in entries:
        name, mode = entry.filename, entry.external_attr >> 16
        if name != entry.orig_filename or (name not in {"manifest.json", "records.json"} and not _MEMBER.fullmatch(name)):
            raise ValueError("Unexpected ZIP member; archive paths are never extracted.")
        if (entry.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("ZIP links, special files, encryption and unsupported compression are not allowed.")
        total += entry.file_size
        limit = MAX_RECORD_BYTES if name.endswith(".json") else MAX_MEMBER_BYTES
        if entry.file_size < 0 or entry.file_size > limit or total > MAX_TOTAL_BYTES:
            raise ValueError("Definition bundle exceeds its decompressed size limit.")
    if not {"manifest.json", "records.json"}.issubset(archive.namelist()):
        raise ValueError("Definition bundle is missing its manifest or records.")
    return set(archive.namelist())


def _read_member(archive, name, expected=None):
    limit = MAX_RECORD_BYTES if name.endswith(".json") else MAX_MEMBER_BYTES
    with archive.open(name) as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Definition bundle member exceeds its decompressed size limit.")
    if expected is not None:
        _shape(expected, ("size", "sha256"), "member checksum")
        if (type(expected["size"]) is not int or expected["size"] != len(payload)
                or expected["sha256"] != hashlib.sha256(payload).hexdigest()):
            raise ValueError("Definition bundle member failed its checksum verification.")
    return payload


def _records(value):
    _shape(value, ("versions", "derivations", "resources"), "record inventory")
    artifacts, revisions = {}, set()
    for key, rows in value.items():
        if not isinstance(rows, list) or len(rows) > MAX_MEMBERS:
            raise ValueError(f"Invalid definition bundle {key} inventory.")
        seen = set()
        for row in rows:
            fields = {"versions": ("ref", "revision", "record"),
                      "derivations": ("ref", "base", "summary", "created_at"),
                      "resources": ("class", "ref", "member")}[key]
            _shape(row, fields, key)
            ref = row["ref"]
            if not isinstance(ref, str) or ref in seen:
                raise ValueError("Duplicate or invalid definition bundle identity.")
            seen.add(ref)
            if key == "resources":
                if row["member"] != _resource_member(row):
                    raise ValueError("Resource member does not match its fixed identity.")
            elif not _VERSION.fullmatch(ref):
                raise ValueError("Expected a fixed definition version ID.")
            elif key == "versions":
                if type(row["revision"]) is not int or not 1 <= row["revision"] < 2**63:
                    raise ValueError("Invalid definition revision number.")
                if not isinstance(row["record"], dict):
                    raise ValueError("Invalid definition record.")
                artifact, kind = row["record"].get("id"), row["record"].get("kind")
                if not isinstance(artifact, str) or not artifact or not isinstance(kind, str):
                    raise ValueError("Definition record requires an artifact ID and kind.")
                if ((artifact, row["revision"]) in revisions
                        or artifact in artifacts and artifacts[artifact] != kind):
                    raise ValueError("Conflicting artifact kind or revision in definition bundle.")
                artifacts[artifact] = kind
                revisions.add((artifact, row["revision"]))
            elif (not isinstance(row["base"], str) or not _VERSION.fullmatch(row["base"])
                  or not isinstance(row["summary"], str) or not isinstance(row["created_at"], str) or not row["created_at"]):
                raise ValueError("Invalid definition derivation metadata.")


def _write_versions(db, records):
    """Preserve immutable rows; an exact repeat can only match existing provenance."""
    derivations = {row["ref"]: row for row in records["derivations"]}
    if set(derivations) - {row["ref"] for row in records["versions"]}:
        raise ValueError("Derivation refers to a version outside this bundle.")
    for item in records["versions"]:
        ref, record, revision = item["ref"], item["record"], item["revision"]
        if not isinstance(record.get("id"), str) or not record["id"]:
            raise ValueError("Definition record requires an artifact ID.")
        for sibling in db.execute("SELECT id,revision FROM versions WHERE artifact=?", (record["id"],)):
            _, previous = _read_record(db, sibling["id"])
            if (previous["kind"] != record.get("kind")
                    or sibling["id"] != ref and sibling["revision"] == revision):
                raise ValueError("Existing artifact kind or revision conflicts with this definition bundle.")
        old = db.execute("SELECT * FROM versions WHERE id=?", (ref,)).fetchone()
        derived = derivations.get(ref)
        if old is not None:
            if old["spec"] != encode(record) or old["revision"] != revision or old["artifact"] != record["id"]:
                raise ValueError("Existing definition version has conflicting content or revision.")
            previous = db.execute("SELECT base,summary,created FROM version_derivations WHERE version=?", (ref,)).fetchone()
            expected = None if derived is None else (derived["base"], derived["summary"], derived["created_at"])
            if (None if previous is None else tuple(previous)) != expected:
                raise ValueError("Existing definition version has conflicting derivation provenance.")
            continue
        db.execute("INSERT INTO versions(id,artifact,revision,spec) VALUES(?,?,?,?)", (ref, record["id"], revision, encode(record)))
    for derived in records["derivations"]:
        db.execute("INSERT OR IGNORE INTO version_derivations(version,base,summary,created) VALUES(?,?,?,?)",
                   (derived["ref"], derived["base"], derived["summary"], derived["created_at"]))


def _write_resources(db, records, payload):
    for kind in ("File", "Directory"):
        for resource in records["resources"]:
            if resource["class"] != kind:
                continue
            data = payload(resource)
            actual = store_file(db, data) if kind == "File" else store_directory(db, _json(data))
            if actual["ref"] != resource["ref"] or (kind == "Directory" and canonical_json_bytes(_json(data)) != data):
                raise ValueError("Resource failed its canonical content identity check.")


def _validate_closure(db, manifest, records):
    actual = _snapshot(db, manifest["roots"])
    for key in records:
        if sorted(actual[key], key=lambda row: row["ref"]) != sorted(records[key], key=lambda row: row["ref"]):
            raise ValueError("Definition bundle has missing or unreferenced closure content.")


@contextmanager
def _validated(path):
    """Stage only data under trusted schema, before opening a destination store."""
    try:
        with tempfile.TemporaryDirectory(prefix="optpilot-definition-inspect-") as temporary:
            with zipfile.ZipFile(path) as archive:
                names = _archive_members(archive)
                manifest = _json(_read_member(archive, "manifest.json"))
                if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
                    raise ValueError("Unsupported definition bundle format; legacy run bundles use experiment bundle APIs.")
                _shape(manifest, ("format", "core_version", "roots", "members"), "manifest")
                if not isinstance(manifest["core_version"], str) or not manifest["core_version"]:
                    raise ValueError("Invalid producing Core version.")
                if manifest["roots"] != _roots(manifest["roots"]):
                    raise ValueError("Bundle roots must be sorted and distinct.")
                members = manifest["members"]
                if not isinstance(members, dict) or set(members) != names - {"manifest.json"}:
                    raise ValueError("ZIP contents differ from the definition bundle manifest.")
                records = _json(_read_member(archive, "records.json", members["records.json"]))
                _records(records)
                if set(members) != {"records.json"} | {row["member"] for row in records["resources"]}:
                    raise ValueError("Definition bundle contains missing or unreferenced ZIP content.")
                with database(temporary) as db, transaction(db):
                    _write_resources(db, records, lambda row: _read_member(archive, row["member"], members[row["member"]]))
                    _write_versions(db, records)
                    _validate_closure(db, manifest, records)
                with database(temporary) as db:
                    db.execute("BEGIN")
                    yield db, manifest, records
    except (KeyError, TypeError, UnicodeError, RecursionError, EOFError, zipfile.BadZipFile, zlib.error, sqlite3.Error) as error:
        raise ValueError(f"Malformed definition bundle: {error}") from error


def inspect(path):
    """Verify structure, identities, closure and compatibility without execution."""
    with _validated(path) as (_, manifest, records):
        return _summary(manifest, records)


def import_bundle(path, store):
    """Import verified definitions atomically, accepting exact repeated imports."""
    destination = Path(store).expanduser().absolute()
    if destination.is_symlink() or (destination / "experiments.sqlite3").is_symlink():
        raise ValueError("Definition bundle destination must not be a symlink.")
    with _validated(path) as (source, manifest, records):
        with database(destination) as db, transaction(db):
            _write_resources(db, records, lambda row: _read_blob(source, row["ref"]))
            _write_versions(db, records)
            _validate_closure(db, manifest, records)
        return {**_summary(manifest, records), "store": str(destination)}
