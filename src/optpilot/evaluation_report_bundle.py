"""Portable copies of one completed report from a sealed Evaluation run."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import zipfile
import zlib

from . import __version__
from ._content_identity import BlobRef, canonical_json_bytes, request_digest
from ._evaluation_records import _boundary
from ._evaluation_store import finite_time
from ._experiment_store import read_database
from .evaluation_queries import _evaluation_definition


FORMAT = "optpilot.evaluation-report-bundle.v1"
_PAYLOAD_LIMITS = {
    "rows.json": 16 * 1024 * 1024,
    "result.json": 16 * 1024 * 1024,
    "observations.json": 2 * 1024 * 1024,
}
_MANIFEST_LIMIT = 16 * 1024
_ZIP_LIMIT = sum(_PAYLOAD_LIMITS.values()) + _MANIFEST_LIMIT + 128 * 1024
_MEASUREMENT_LIMIT = 1000
_ID_BYTES = 1024
_VERSION = re.compile(r"v-[0-9a-f]{64}\Z")
_MEASUREMENT_FIELDS = (
    "id", "purpose", "task_instance_version", "candidate_version", "status", "start", "end",
    "created_at", "updated_at",
)
_OMITTED = (
    "call, execution and system observations",
    "raw measurement evidence, issues and runtime journals",
    "definitions, source files and resources",
    "RuntimeSettings, credentials and backend resolutions",
    "other report revisions and runs",
)


def _shape(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f"Invalid {label} fields in Evaluation report bundle.")


def _text(value, *, fixed=False):
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > _ID_BYTES
            or (fixed and not _VERSION.fullmatch(value))):
        raise ValueError("Invalid Evaluation report bundle identity.")


def _revision(value):
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError("Report revision must be a positive integer within the ledger range.")


def _timestamp(value):
    if value is None:
        raise ValueError("Evaluation report bundle timestamps must be explicit finite numbers.")
    return finite_time(value)


def _canonical(payload):
    try:
        value = json.loads(payload)
        if canonical_json_bytes(value) == payload:
            return value
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError("Invalid canonical JSON in Evaluation report bundle.") from error
    raise ValueError("Invalid canonical JSON in Evaluation report bundle.")


def _selected(db, version, run_id, revision):
    _text(version, fixed=True)
    _text(run_id)
    _revision(revision)
    definition = _evaluation_definition(db, version)
    run = db.execute(
        """SELECT allocated_at,admitted_at,activity_ended_at,sealed_at,report_revision
           FROM evaluation_runs WHERE id=? AND evaluation_version=?""", (run_id, version),
    ).fetchone()
    if run is None:
        raise ValueError("Unknown Evaluation run for this fixed version.")
    if run["sealed_at"] is None or run["activity_ended_at"] is None:
        raise ValueError("Only a sealed Evaluation run can be bundled.")
    report = db.execute(
        """SELECT r.rows_blob,r.rows_digest,r.triggered_at,r.finished_at,
                  length(b.bytes) AS rows_size,typeof(b.bytes) AS rows_type,
                  length(CAST(r.result_json AS BLOB)) AS result_size
           FROM evaluation_reports r LEFT JOIN blobs b ON b.id=r.rows_blob
           WHERE r.evaluation_run_id=? AND r.revision=?""", (run_id, revision),
    ).fetchone()
    if report is None or revision > run["report_revision"]:
        raise ValueError("Unknown report revision for this Evaluation run.")
    if report["finished_at"] is None or report["result_size"] is None:
        raise ValueError("Only a completed report revision can be bundled.")
    if report["rows_type"] != "blob":
        raise ValueError("The report's frozen rows are missing or are not bytes.")
    if (report["rows_size"] > _PAYLOAD_LIMITS["rows.json"]
            or report["result_size"] > _PAYLOAD_LIMITS["result.json"]):
        raise ValueError("Report rows or result exceed the Evaluation report bundle size limit.")
    return {
        "evaluation_version": version,
        "evaluation_run_id": run_id,
        "revision": revision,
        "allocated_at": run["allocated_at"],
        "admitted_at": run["admitted_at"],
        "activity_ended_at": run["activity_ended_at"],
        "sealed_at": run["sealed_at"],
        "triggered_at": report["triggered_at"],
        "finished_at": report["finished_at"],
        "rows_blob": report["rows_blob"],
        "rows_digest": report["rows_digest"],
        "aggregate_configured": "aggregate" in definition["spec"]["report"],
    }, {"rows": report["rows_size"], "result": report["result_size"]}


def _report_payloads(report, rows_json, result_json):
    if str(BlobRef.from_bytes(rows_json)) != report["rows_blob"]:
        raise ValueError("Report rows failed their frozen blob identity check.")
    rows = _canonical(rows_json)
    if not isinstance(rows, list) or request_digest(rows) != report["rows_digest"]:
        raise ValueError("Report rows digest does not match the frozen input.")
    result = _canonical(result_json)
    if (not isinstance(result, dict) or "rows" not in result
            or canonical_json_bytes(result["rows"]) != rows_json):
        raise ValueError("Saved ReportResult does not match its frozen rows.")
    if not report["aggregate_configured"] and result.keys() == {"rows"}:
        aggregate = "not_configured"
    elif report["aggregate_configured"] and result.keys() == {"rows", "aggregate"}:
        aggregate = "value"
    elif (report["aggregate_configured"] and result.keys() == {"rows", "error"}
          and isinstance(result["error"], str)):
        aggregate = "error"
    else:
        raise ValueError("Saved ReportResult does not match the Evaluation aggregate configuration.")
    return aggregate


def _measurement_observations(db, run_id):
    sizes = db.execute(
        """SELECT length(CAST(measurement_id AS BLOB))>? OR length(CAST(task_instance_version AS BLOB))>?
                  OR length(CAST(candidate_version AS BLOB))>? OR COALESCE(length(CAST(start_json AS BLOB))>4096,0)
                  OR COALESCE(length(CAST(end_json AS BLOB))>4096,0)
           FROM evaluation_measurements WHERE evaluation_run_id=? ORDER BY rowid LIMIT ?""",
        (_ID_BYTES, _ID_BYTES, _ID_BYTES, run_id, _MEASUREMENT_LIMIT + 1),
    ).fetchall()
    if len(sizes) > _MEASUREMENT_LIMIT or any(row[0] for row in sizes):
        return {"coverage": "limit_exceeded", "items": []}
    rows = db.execute(
        """SELECT measurement_id AS id,purpose,task_instance_version,candidate_version,status,
                  start_json AS start,end_json AS end,created_at,updated_at
           FROM evaluation_measurements WHERE evaluation_run_id=? ORDER BY rowid""", (run_id,),
    )
    items = []
    for row in rows:
        item = {field: row[field] for field in _MEASUREMENT_FIELDS}
        for boundary in ("start", "end"):
            if item[boundary] is not None:
                item[boundary] = _canonical(item[boundary].encode("utf-8"))
        items.append(item)
    return {"coverage": "complete", "items": items}


def _validate_observations(observations):
    _shape(observations, ("observed_at", "measurements"), "observation")
    _timestamp(observations["observed_at"])
    measurements = observations["measurements"]
    _shape(measurements, ("coverage", "items"), "measurement observation collection")
    items = measurements["items"]
    if (not isinstance(items, list) or len(items) > _MEASUREMENT_LIMIT
            or measurements["coverage"] not in ("complete", "limit_exceeded")
            or (measurements["coverage"] == "limit_exceeded" and items)):
        raise ValueError("Invalid measurement observation coverage.")
    seen = set()
    for measurement in items:
        _shape(measurement, _MEASUREMENT_FIELDS, "measurement observation")
        identity = measurement["id"]
        _text(identity)
        if identity in seen:
            raise ValueError("Duplicate measurement observation.")
        seen.add(identity)
        for name in ("task_instance_version", "candidate_version"):
            _text(measurement[name], fixed=True)
        if measurement["purpose"] not in ("trial", "final", "auxiliary"):
            raise ValueError("Invalid measurement observation purpose.")
        if measurement["status"] not in ("completed", "failed", "cancelled", "unsupported"):
            raise ValueError("Invalid sealed measurement observation status.")
        if _timestamp(measurement["updated_at"]) < _timestamp(measurement["created_at"]):
            raise ValueError("Measurement observation update precedes its creation.")
        start, end = measurement["start"], measurement["end"]
        if (start is None) != (end is None):
            raise ValueError("A sealed measurement observation requires both boundaries or neither.")
        if (measurement["status"] == "completed" and start is None
                or measurement["status"] == "unsupported" and start is not None):
            raise ValueError("Invalid measurement observation boundaries.")
        if start is not None:
            _boundary(start)
            _boundary(end)
            if end["position"] < start["position"] or end["wall_time"] < start["wall_time"]:
                raise ValueError("Invalid measurement observation boundaries.")


def _checksums(payload):
    return {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def _report_digest(report, members):
    return request_digest([FORMAT, report, members["rows.json"], members["result.json"]])


def _validate_report(report):
    _shape(report, ("evaluation_version", "evaluation_run_id", "revision", "allocated_at",
                   "admitted_at", "activity_ended_at", "sealed_at", "triggered_at", "finished_at",
                   "rows_blob", "rows_digest", "aggregate_configured"), "report metadata")
    _text(report["evaluation_version"], fixed=True)
    _text(report["evaluation_run_id"])
    _revision(report["revision"])
    BlobRef.parse(report["rows_blob"])
    if (not isinstance(report["rows_digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", report["rows_digest"])
            or type(report["aggregate_configured"]) is not bool):
        raise ValueError("Invalid Evaluation report rows digest or aggregate configuration.")
    allocated, admitted, activity_ended, sealed, triggered, finished = (
        _timestamp(report[name]) for name in (
            "allocated_at", "admitted_at", "activity_ended_at", "sealed_at", "triggered_at", "finished_at",
        )
    )
    if not (allocated <= admitted <= activity_ended <= sealed and allocated <= triggered <= finished <= sealed):
        raise ValueError("Invalid Evaluation report or run time order.")


def _metadata(manifest, aggregate, observations):
    measurements = observations["measurements"]
    return {
        "format": FORMAT, "core_version": manifest["core_version"], **manifest["report"],
        "report_digest": manifest["report_digest"], "aggregate_status": aggregate,
        "includes_private": True, "integrity_verified": True, "producer_authenticated": False,
        "observed_at": observations["observed_at"],
        "measurement_observations": {"count": len(measurements["items"]), "coverage": measurements["coverage"]},
        "omitted": list(_OMITTED),
    }


def preview(store, evaluation_version, run_id, *, revision):
    """Review scope and payload sizes without reading report values."""
    with read_database(store) as db:
        report, sizes = _selected(db, evaluation_version, run_id, revision)
        _validate_report(report)
    public_report = {key: value for key, value in report.items() if key not in ("rows_blob", "rows_digest")}
    return {
        "format": FORMAT, **public_report, "report_bytes": sizes, "requires_private_opt_in": True,
        "measurement_observation_limit": _MEASUREMENT_LIMIT, "omitted": list(_OMITTED),
    }


def export(store, evaluation_version, run_id, output, *, revision, include_private=False):
    """Publish a private archive atomically without replacing an existing file."""
    if include_private is not True:
        raise ValueError("Exact reports can contain private values. Review bundle preview and pass --include-private.")
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists: {output}")
    with read_database(store) as db:
        report, _ = _selected(db, evaluation_version, run_id, revision)
        _validate_report(report)
        rows_json, result_json = db.execute(
            """SELECT b.bytes,CAST(r.result_json AS BLOB) FROM evaluation_reports r
               JOIN blobs b ON b.id=r.rows_blob WHERE r.evaluation_run_id=? AND r.revision=?""",
            (run_id, revision),
        ).fetchone()
        aggregate = _report_payloads(report, rows_json, result_json)
        observations = {"observed_at": time.time(), "measurements": _measurement_observations(db, run_id)}
        _validate_observations(observations)
    payloads = {
        "rows.json": rows_json, "result.json": result_json,
        "observations.json": canonical_json_bytes(observations),
    }
    if len(payloads["observations.json"]) > _PAYLOAD_LIMITS["observations.json"]:
        observations["measurements"] = {"coverage": "limit_exceeded", "items": []}
        payloads["observations.json"] = canonical_json_bytes(observations)
    members = {name: _checksums(payload) for name, payload in payloads.items()}
    manifest = {
        "format": FORMAT, "core_version": __version__, "includes_private": True, "report": report,
        "report_digest": _report_digest(report, members), "members": members,
    }
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-report-", dir=output.parent) as temporary:
        pending = Path(temporary) / "bundle.zip"
        pending.touch(mode=0o600)
        with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", canonical_json_bytes(manifest))
            for name, payload in payloads.items():
                archive.writestr(name, payload)
        os.link(pending, output)
    return {**_metadata(manifest, aggregate, observations), "path": str(output)}


def _member(archive, entry, limit):
    mode = entry.external_attr >> 16
    if (entry.filename != entry.orig_filename or entry.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
            or entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        raise ValueError("Unexpected ZIP member type in Evaluation report bundle.")
    if not 0 <= entry.file_size <= limit:
        raise ValueError("Evaluation report bundle member exceeds its decompressed size limit.")
    with archive.open(entry) as stream:
        payload = stream.read(limit + 1)
    if len(payload) != entry.file_size:
        raise ValueError("Evaluation report bundle member size differs from its ZIP entry.")
    return payload


def read(path):
    """Verify an archive offline and return the exact saved report bytes."""
    limits = {"manifest.json": _MANIFEST_LIMIT, **_PAYLOAD_LIMITS}
    try:
        source_path = Path(path).expanduser()
        if not stat.S_ISREG(source_path.stat().st_mode):
            raise ValueError("Evaluation report bundle requires a regular ZIP file.")
        with open(source_path, "rb", opener=_open_archive) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Evaluation report bundle requires a regular ZIP file.")
            if info.st_size > _ZIP_LIMIT:
                raise ValueError("Evaluation report ZIP exceeds its file size limit.")
            payloads, manifest = _read_zip(source, limits)
        members = manifest["members"]
        report = manifest["report"]
        aggregate = _report_payloads(report, payloads["rows.json"], payloads["result.json"])
        if manifest["report_digest"] != _report_digest(report, members):
            raise ValueError("Evaluation report archive identity failed its digest verification.")
        observations = _canonical(payloads["observations.json"])
        _validate_observations(observations)
        return {
            "metadata": _metadata(manifest, aggregate, observations),
            "rows_json": payloads["rows.json"], "result_json": payloads["result.json"],
            "observations": observations,
        }
    except (KeyError, TypeError, UnicodeError, RecursionError, EOFError, zipfile.BadZipFile, zlib.error) as error:
        raise ValueError("Malformed Evaluation report bundle.") from error


def _open_archive(path, flags):
    # Check the opened descriptor without waiting if the path was replaced by a pipe.
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _read_zip(source, limits):
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        by_name = {entry.filename: entry for entry in entries}
        if len(entries) != len(limits) or by_name.keys() != limits.keys():
            raise ValueError("Unexpected, duplicate, or missing ZIP members in Evaluation report bundle.")
        manifest = _canonical(_member(archive, by_name["manifest.json"], _MANIFEST_LIMIT))
        _shape(manifest, ("format", "core_version", "includes_private", "report", "report_digest", "members"),
               "manifest")
        if manifest["format"] != FORMAT or manifest["includes_private"] is not True:
            raise ValueError("Unsupported Evaluation report bundle format or content policy.")
        _text(manifest["core_version"])
        _validate_report(manifest["report"])
        members = manifest["members"]
        _shape(members, _PAYLOAD_LIMITS, "manifest member inventory")
        payloads = {}
        for name, limit in _PAYLOAD_LIMITS.items():
            expected = members[name]
            _shape(expected, ("size", "sha256"), "manifest member checksum")
            payload = _member(archive, by_name[name], limit)
            if type(expected["size"]) is not int or expected != _checksums(payload):
                raise ValueError("Evaluation report bundle member failed its checksum verification.")
            payloads[name] = payload
    return payloads, manifest


def inspect(path):
    """Verify an archive offline and return metadata without report values."""
    return read(path)["metadata"]
