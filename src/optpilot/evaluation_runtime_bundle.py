"""Portable, verified observations for one sealed Evaluation run."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import zipfile
import zlib

from . import __version__
from ._content_identity import BlobRef, canonical_json_bytes, request_digest
from ._evaluation_executions import _STATES
from ._evaluation_records import _snapshot as _validate_call_snapshot, validate_message_envelope
from ._evaluation_runtime_archive_source import MAX_EVIDENCE_BYTES, MAX_ITEM_BYTES, MAX_ITEMS, snapshot, validate_run
from .evaluation_report_bundle import _canonical, _checksums, _member, _open_archive, _shape, _text, _timestamp


FORMAT = "optpilot.evaluation-runtime-bundle.v1"
_MANIFEST_LIMIT = 16 * 1024
_ZIP_LIMIT = MAX_EVIDENCE_BYTES + _MANIFEST_LIMIT + 128 * 1024
_RUN_FIELDS = ("evaluation_version", "evaluation_run_id", "allocated_at", "admitted_at",
               "activity_ended_at", "sealed_at")
_OMISSIONS = (
    "backend native state and identifiers",
    "call principals, control records, separate argument blobs and runtime journals",
    "unattributed system history and measurement links on shared or connected systems",
    "definitions, report revisions, source files and resources",
    "RuntimeSettings, credentials, provider receipts and backend resolutions",
)


def _number(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid Evaluation runtime archive integer.")


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field in saved runtime evidence.")
        result[key] = value
    return result


def _nonfinite(_):
    raise ValueError("Nonfinite number in saved runtime evidence.")


def _raw_json(payload):
    # These database TEXT values are stored inside the archive as JSON strings
    # so the original numeric lexemes are available even through JS tools.
    try:
        if isinstance(payload, str) and len(payload.encode("utf-8")) <= MAX_ITEM_BYTES:
            return json.loads(payload, object_pairs_hook=_json_object, parse_float=Decimal, parse_constant=_nonfinite)
    except (ArithmeticError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid saved runtime JSON.") from error
    raise ValueError("Invalid or oversized saved runtime JSON.")


def _identities(items):
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ValueError("Invalid Evaluation runtime archive record count.")
    seen = set()
    for identity in items:
        _text(identity)
        if identity in seen:
            raise ValueError("Duplicate Evaluation runtime archive identity.")
        seen.add(identity)
    return seen


def _activity(item, fields):
    _shape(item, ("id", "created_at", "updated_at", *fields), "runtime activity")
    _text(item["id"])
    if _timestamp(item["created_at"]) > _timestamp(item["updated_at"]):
        raise ValueError("Runtime activity update precedes its creation.")


def _call(item):
    _activity(item, ("measurement_id", "system_id", "operation", "snapshot_json", "record_ids"))
    for field in ("measurement_id", "system_id", "operation"):
        _text(item[field])
    observed = _raw_json(item["snapshot_json"])
    _validate_call_snapshot(observed)
    if observed["call_id"] != item["id"]:
        raise ValueError("Saved call snapshot has a different identity.")
    return _identities(item["record_ids"])


def _execution(item):
    _activity(item, ("status", "uncertainty", "result_json"))
    if item["status"] not in _STATES or type(item["uncertainty"]) is not bool:
        raise ValueError("Invalid saved execution state.")
    result = _raw_json(item["result_json"])
    if not isinstance(result, dict) or result.get("status") not in ("pending", "available", "incomplete", "unavailable"):
        raise ValueError("Invalid saved execution result status.")
    fields = {"status", "usage", "issues"}
    if result["status"] in ("available", "incomplete") and "value" in result:
        fields.add("value")
    if result["status"] == "available" and "value" not in fields:
        raise ValueError("Available execution result requires a value.")
    _shape(result, fields, "execution result")
    if not isinstance(result["issues"], list) or any(not isinstance(issue, str) for issue in result["issues"]):
        raise ValueError("Invalid saved execution result issues.")
    if not isinstance(result["usage"], list):
        raise ValueError("Invalid saved execution result usage.")
    for usage in result["usage"]:
        _shape(usage, ("cost_id", "meter", "amount", "record_ids"), "execution usage")
        _text(usage["cost_id"])
        if not isinstance(usage["meter"], str) or type(usage["amount"]) not in (int, Decimal):
            raise ValueError("Invalid saved execution usage amount or meter.")
        if not isinstance(usage["record_ids"], list) or any(not isinstance(ref, str) or not ref for ref in usage["record_ids"]):
            raise ValueError("Invalid saved execution usage record references.")


def _record(item, call_owners):
    _shape(item, ("id", "system_id", "position", "wall_time", "message_id", "sender_id", "sequence",
                   "payload_type", "call_id", "measurement_ids", "envelope_blob", "envelope_json"), "system record")
    for field in ("id", "system_id", "message_id", "sender_id"):
        _text(item[field])
    _number(item["position"], 1)
    _number(item["sequence"], 1)
    _timestamp(item["wall_time"])
    measurements = _identities(item["measurement_ids"])
    if not isinstance(item["envelope_json"], str):
        raise ValueError("Invalid saved system envelope.")
    payload = item["envelope_json"].encode("utf-8")
    if len(payload) > MAX_ITEM_BYTES:
        raise ValueError("Oversized saved system envelope.")
    if str(BlobRef.from_bytes(payload)) != item["envelope_blob"]:
        raise ValueError("Saved system envelope failed its frozen blob identity check.")
    envelope = validate_message_envelope(_canonical(payload))
    if any(envelope[field] != item[field] for field in ("system_id", "message_id", "sender_id", "sequence")):
        raise ValueError("Saved system envelope disagrees with its fixed record identity.")
    body = envelope["payload"]
    if body["type"] != item["payload_type"]:
        raise ValueError("Saved system envelope has a different payload type.")
    owner = call_owners.get(item["id"])
    if owner is None:
        if item["call_id"] is not None or not measurements:
            raise ValueError("Archived system record lacks an owned call or measurement.")
    else:
        expected_call, expected_system = owner
        body_call = body["snapshot"]["call_id"] if body["type"] == "call_status" else body.get("call_id")
        if item["call_id"] != expected_call or body_call != expected_call or item["system_id"] != expected_system:
            raise ValueError("Archived system record disagrees with its owning call.")


def _evidence(evidence):
    _shape(evidence, ("calls", "executions", "system_records", "omitted"), "runtime evidence")
    _shape(evidence["omitted"], ("shared_executions", "shared_or_connected_measurement_links"), "runtime omissions")
    for count in evidence["omitted"].values():
        _number(count)
    for key in ("calls", "executions", "system_records"):
        items = evidence[key]
        if not isinstance(items, list) or len(items) > MAX_ITEMS or any(not isinstance(item, dict) for item in items):
            raise ValueError("Invalid Evaluation runtime evidence inventory.")
        _identities([item.get("id") for item in items])
    call_owners = {}
    for item in evidence["calls"]:
        for identity in _call(item):
            if identity in call_owners:
                raise ValueError("Archived system record has conflicting call owners.")
            call_owners[identity] = (item["id"], item["system_id"])
    for item in evidence["executions"]:
        _execution(item)
    for item in evidence["system_records"]:
        _record(item, call_owners)
    records = evidence["system_records"]
    if (call_owners.keys() - {item["id"] for item in records}
            or len({item["message_id"] for item in records}) != len(records)
            or len({(item["system_id"], item["position"]) for item in records}) != len(records)
            or len({(item["sender_id"], item["sequence"]) for item in records}) != len(records)):
        raise ValueError("Evaluation runtime archive has missing or conflicting system records.")


def _metadata(manifest, evidence):
    return {
        "format": FORMAT, "core_version": manifest["core_version"], **manifest["run"],
        "observed_at": manifest["observed_at"], "archive_digest": manifest["archive_digest"],
        "includes_private": True, "integrity_verified": True, "producer_authenticated": False,
        "counts": {key: len(evidence[key]) for key in ("calls", "executions", "system_records")},
        "omitted_counts": evidence["omitted"], "omitted_scope": list(_OMISSIONS),
    }


def preview(store, evaluation_version, run_id):
    """Show the selection and archive policy without retrieving private evidence."""
    run, scope = snapshot(store, evaluation_version, run_id, include_evidence=False)
    return {
        "format": FORMAT, **run, **scope, "requires_private_opt_in": True,
        "record_limit": MAX_ITEMS, "evidence_byte_limit": MAX_EVIDENCE_BYTES, "omitted_scope": list(_OMISSIONS),
    }


def _digest(manifest):
    return request_digest([FORMAT, manifest["run"], manifest["observed_at"], manifest["evidence"]])


def export(store, evaluation_version, run_id, output, *, include_private=False):
    """Write one verified runtime archive to a new private ZIP file."""
    if include_private is not True:
        raise ValueError("Runtime evidence can contain private values. Review preview and pass --include-private.")
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists: {output}")
    observed_at = time.time()
    run, evidence = snapshot(store, evaluation_version, run_id, include_evidence=True)
    _evidence(evidence)
    payload = canonical_json_bytes(evidence)
    if len(payload) > MAX_EVIDENCE_BYTES:
        raise ValueError("Evaluation runtime archive exceeds its evidence size limit.")
    manifest = {
        "format": FORMAT, "core_version": __version__, "includes_private": True,
        "run": run, "observed_at": observed_at, "evidence": _checksums(payload),
    }
    manifest["archive_digest"] = _digest(manifest)
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-runtime-", dir=output.parent) as temporary:
        pending = Path(temporary) / "bundle.zip"
        pending.touch(mode=0o600)
        with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", canonical_json_bytes(manifest))
            archive.writestr("evidence.json", payload)
        os.link(pending, output)
    return {**_metadata(manifest, evidence), "path": str(output)}


def _read_archive(source):
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        by_name = {entry.filename: entry for entry in entries}
        if len(entries) != 2 or by_name.keys() != {"manifest.json", "evidence.json"}:
            raise ValueError("Unexpected, duplicate or missing members in Evaluation runtime archive.")
        manifest = _canonical(_member(archive, by_name["manifest.json"], _MANIFEST_LIMIT))
        _shape(manifest, ("format", "core_version", "includes_private", "run", "observed_at", "evidence",
                          "archive_digest"), "runtime manifest")
        if manifest["format"] != FORMAT or manifest["includes_private"] is not True:
            raise ValueError("Unsupported Evaluation runtime archive format or content policy.")
        _text(manifest["core_version"])
        _shape(manifest["run"], _RUN_FIELDS, "runtime archive identity")
        validate_run(manifest["run"])
        _timestamp(manifest["observed_at"])
        _shape(manifest["evidence"], ("size", "sha256"), "runtime evidence checksum")
        payload = _member(archive, by_name["evidence.json"], MAX_EVIDENCE_BYTES)
        if type(manifest["evidence"]["size"]) is not int or manifest["evidence"] != _checksums(payload):
            raise ValueError("Evaluation runtime evidence failed its checksum verification.")
        if manifest["archive_digest"] != _digest(manifest):
            raise ValueError("Evaluation runtime archive identity failed its digest verification.")
        return manifest, payload


def read(path):
    """Verify and read a saved runtime archive without loading its source ledger."""
    try:
        source_path = Path(path).expanduser()
        if not stat.S_ISREG(source_path.stat().st_mode):
            raise ValueError("Evaluation runtime archive requires a regular ZIP file.")
        with open(source_path, "rb", opener=_open_archive) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Evaluation runtime archive requires a regular ZIP file.")
            if info.st_size > _ZIP_LIMIT:
                raise ValueError("Evaluation runtime ZIP exceeds its file size limit.")
            manifest, payload = _read_archive(source)
        evidence = _canonical(payload)
        _evidence(evidence)
        return {"metadata": _metadata(manifest, evidence), "evidence_json": payload, "evidence": evidence}
    except (ArithmeticError, KeyError, TypeError, UnicodeError, RecursionError, EOFError,
            zipfile.BadZipFile, zlib.error) as error:
        raise ValueError("Malformed Evaluation runtime archive.") from error


def inspect(path):
    """Verify the archive offline and return its identities, counts and scope."""
    return read(path)["metadata"]
