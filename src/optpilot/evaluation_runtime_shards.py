"""Bounded, offline runtime evidence shards for one sealed Evaluation."""

import contextlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

from . import __version__
from ._content_identity import canonical_json_bytes, request_digest
from ._evaluation_runtime_archive_source import (
    MAX_EVIDENCE_BYTES, MAX_ITEMS, MAX_MEASUREMENT_REFERENCES, sharded_snapshot, validate_run,
)
from .evaluation_report_bundle import _canonical, _checksums, _shape, _text, _timestamp
from .evaluation_runtime_bundle import (
    _OMISSIONS, _RUN_FIELDS, _call, _evidence, _execution, _number, _record, preview as _preview,
)


FORMAT = "optpilot.evaluation-runtime-shards.v1"
PAGED_FORMAT = "optpilot.evaluation-runtime-shards.v2"
_MANIFEST = "manifest.json"
_MANIFEST_LIMIT = 128 * 1024
_TARGET_BYTES = 4 * 1024 * 1024
_CONTEXT_TARGET_BYTES = 4 * 1024 * 1024
_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_SHARDS = 512
_MAX_EXECUTIONS = 1_000_000
_INDEX_BYTES = 256 * 1024 * 1024
_COUNT_FIELDS = ("calls", "executions", "system_records")
_OMISSION_FIELDS = ("shared_executions", "shared_or_connected_measurement_links")
_PART_ORDER = {"calls": 0, "system_records": 1, "executions": 2}


def _part_name(number):
    return f"shard-{number:04d}.json"


def _digest(manifest):
    return request_digest({key: value for key, value in manifest.items() if key != "archive_digest"})


def _parts(rows, validate, target_bytes):
    items, size = [], 2
    for item in rows:
        validate(item)
        encoded = canonical_json_bytes(item)
        if len(encoded) + 2 > MAX_EVIDENCE_BYTES:
            raise ValueError("A runtime evidence record exceeds the shard size limit.")
        if items and (len(items) >= MAX_ITEMS or size + len(encoded) + 1 > target_bytes):
            yield b"[" + b",".join(items) + b"]", len(items)
            items, size = [], 2
        size += len(encoded) + bool(items)
        items.append(encoded)
    if items:
        yield b"[" + b",".join(items) + b"]", len(items)


def _write_private(path, payload):
    path.touch(mode=0o600, exist_ok=False)
    path.write_bytes(payload)


def _publish(staged, output, names):
    # The new directory reserves the destination. A complete manifest is published last.
    output.mkdir(mode=0o700)
    published = []
    try:
        for name in (*names, _MANIFEST):
            os.link(staged / name, output / name)
            published.append(name)
    except BaseException:
        for name in reversed(published):
            (output / name).unlink()
        output.rmdir()
        raise


def _metadata(manifest):
    return {
        **manifest, **manifest["run"], "integrity_verified": True, "producer_authenticated": False,
        "omitted_scope": list(_OMISSIONS),
    }


def preview(store, evaluation_version, run_id):
    """Return scope and the two separate limits before accessing private evidence."""
    scope = _preview(store, evaluation_version, run_id)
    return {
        **scope, "format": FORMAT, "paged_format": PAGED_FORMAT, "shard_limit": _MAX_SHARDS,
        "total_evidence_byte_limit": _TOTAL_BYTES, "execution_limit": _MAX_EXECUTIONS,
        "measurement_reference_limit": MAX_MEASUREMENT_REFERENCES, "record_limit_applies_to": "each shard",
    }


@contextlib.contextmanager
def _scratch_index():
    try:
        with tempfile.TemporaryDirectory(prefix="optpilot-runtime-shard-index-") as directory, contextlib.closing(
            sqlite3.connect(Path(directory) / "ids.sqlite3")
        ) as index:
            index.execute("PRAGMA journal_mode=OFF")
            index.execute("PRAGMA cache_size=-4096")
            page_size = index.execute("PRAGMA page_size").fetchone()[0]
            index.execute(f"PRAGMA max_page_count={_INDEX_BYTES // page_size}")
            yield index
    except sqlite3.Error as error:
        raise ValueError("Could not validate Evaluation runtime shard identities within the scratch index limits.") from error


def _export_record(item):
    call_id = item["call_id"]
    owners = {item["id"]: (call_id, item["system_id"])} if call_id is not None else {}
    _record(item, owners)


def export(store, evaluation_version, run_id, output, *, include_private=False):
    """Copy verified source values into a private directory with bounded shards."""
    if include_private is not True:
        raise ValueError("Runtime evidence can contain private values. Review preview and pass --include-private.")
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists: {output}")
    observed_at = time.time()
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-shards-", dir=output.parent) as temporary:
        staged = Path(temporary)
        entries, total = [None], 0
        counts = dict.fromkeys(_COUNT_FIELDS, 0)

        def write_part(payload, kind, count, *, first=False):
            nonlocal total
            total += len(payload)
            if len(payload) > MAX_EVIDENCE_BYTES or total > _TOTAL_BYTES or (not first and len(entries) >= _MAX_SHARDS):
                raise ValueError("Evaluation runtime archive exceeds its shard or total evidence limit.")
            number = 1 if first else len(entries) + 1
            _write_private(staged / _part_name(number), payload)
            entry = {"number": number, "kind": kind, "count": count, **_checksums(payload)}
            if first:
                entries[0] = entry
            else:
                entries.append(entry)

        def write_rows(kind, rows, validate, target_bytes):
            for payload, count in _parts(rows, validate, target_bytes):
                counts[kind] += count
                if counts[kind] > _MAX_EXECUTIONS:
                    raise ValueError("Evaluation runtime archive exceeds its total record count limit.")
                write_part(payload, kind, count)

        with _scratch_index() as index, sharded_snapshot(store, evaluation_version, run_id, index) as source:
            run, calls, records, executions, omitted = source
            write_rows("calls", calls, _call, _CONTEXT_TARGET_BYTES)
            write_rows("system_records", records, _export_record, _CONTEXT_TARGET_BYTES)
            context = {"calls": [], "executions": [], "system_records": [], "omitted": omitted}
            context_count = 0
            bundle_format = PAGED_FORMAT
            # Preserve the original single context layout for bounded small runs.
            if (len({entry["kind"] for entry in entries[1:]}) == len(entries) - 1
                    and total + _MANIFEST_LIMIT <= MAX_EVIDENCE_BYTES):
                for entry in entries[1:]:
                    path = staged / _part_name(entry["number"])
                    context[entry["kind"]] = _canonical(_read_file(path, entry["size"]))
                    path.unlink()
                _evidence(context)
                context_count = counts["calls"] + counts["system_records"]
                entries[1:] = []
                total = 0
                bundle_format = FORMAT
            write_part(canonical_json_bytes(context), "context", context_count, first=True)
            del context
            write_rows("executions", executions, _execution, _TARGET_BYTES)
        manifest = {
            "format": bundle_format, "core_version": __version__, "includes_private": True,
            "run": run, "observed_at": observed_at, "counts": counts,
            "omitted_counts": omitted, "shards": entries,
        }
        manifest["archive_digest"] = _digest(manifest)
        _validate_manifest(manifest)
        payload = canonical_json_bytes(manifest)
        if len(payload) > _MANIFEST_LIMIT:
            raise ValueError("Evaluation runtime archive exceeds its manifest size limit.")
        _write_private(staged / _MANIFEST, payload)
        _publish(staged, output, [_part_name(entry["number"]) for entry in entries])
    return {**_metadata(manifest), "path": str(output)}


def _validate_manifest(manifest):
    _shape(manifest, ("format", "core_version", "includes_private", "run", "observed_at", "counts",
                      "omitted_counts", "shards", "archive_digest"), "runtime shard manifest")
    if manifest["format"] not in (FORMAT, PAGED_FORMAT) or manifest["includes_private"] is not True:
        raise ValueError("Unsupported Evaluation runtime shard format or content policy.")
    _text(manifest["core_version"])
    _shape(manifest["run"], _RUN_FIELDS, "runtime archive identity")
    validate_run(manifest["run"])
    _timestamp(manifest["observed_at"])
    counts = manifest["counts"]
    _shape(counts, _COUNT_FIELDS, "runtime shard counts")
    _shape(manifest["omitted_counts"], _OMISSION_FIELDS, "runtime shard omissions")
    for value in (*counts.values(), *manifest["omitted_counts"].values()):
        _number(value)
    if any(count > _MAX_EXECUTIONS for count in counts.values()):
        raise ValueError("Evaluation runtime archive exceeds its record-count limit.")
    paged = manifest["format"] == PAGED_FORMAT
    if not paged and (counts["calls"] > MAX_ITEMS or counts["system_records"] > MAX_ITEMS):
        raise ValueError("Evaluation runtime archive exceeds its record-count limit.")
    entries = manifest["shards"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_SHARDS:
        raise ValueError("Invalid Evaluation runtime shard count.")
    seen_counts = dict.fromkeys(_COUNT_FIELDS, 0)
    phase = -1
    for number, entry in enumerate(entries, 1):
        _shape(entry, ("number", "kind", "count", "size", "sha256"), "runtime shard inventory")
        for name in ("number", "count", "size"):
            _number(entry[name])
        kind = entry["kind"]
        if (entry["number"] != number or not 1 <= entry["size"] <= MAX_EVIDENCE_BYTES
                or not isinstance(entry["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise ValueError("Invalid Evaluation runtime shard inventory.")
        if number == 1:
            if kind != "context":
                raise ValueError("Invalid Evaluation runtime shard inventory.")
            continue
        allowed = _PART_ORDER if paged else ("executions",)
        if not isinstance(kind, str) or kind not in allowed or _PART_ORDER[kind] < phase:
            raise ValueError("Invalid Evaluation runtime shard inventory.")
        phase = _PART_ORDER[kind]
        if not 1 <= entry["count"] <= MAX_ITEMS:
            raise ValueError("Invalid Evaluation runtime shard record count.")
        seen_counts[kind] += entry["count"]
    context_count = 0 if paged else counts["calls"] + counts["system_records"]
    if not paged:
        seen_counts.update(calls=counts["calls"], system_records=counts["system_records"])
    if (entries[0]["count"] != context_count
            or seen_counts != counts
            or sum(entry["size"] for entry in entries) > _TOTAL_BYTES
            or manifest["archive_digest"] != _digest(manifest)):
        raise ValueError("Evaluation runtime shard archive sizes, counts or digest do not match.")


def _read_file(path, limit):
    from .evaluation_archive import _regular_file

    with _regular_file(path, limit) as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("An Evaluation runtime shard exceeds its file size limit.")
    return payload


def _verify_inventory(directory, entries):
    expected = {_MANIFEST, *(_part_name(entry["number"]) for entry in entries)}
    with os.scandir(directory) as members:
        for member in members:
            if member.name not in expected or not member.is_file(follow_symlinks=False):
                raise ValueError("Unexpected or unsafe member in Evaluation runtime shards.")
            expected.remove(member.name)
    if expected:
        raise ValueError("Missing members in Evaluation runtime shards.")


def _verify_context(context, manifest):
    _evidence(context)
    counts = manifest["counts"] if manifest["format"] == FORMAT else {"calls": 0, "system_records": 0}
    if (context["executions"] or len(context["calls"]) != counts["calls"]
            or len(context["system_records"]) != counts["system_records"]
            or context["omitted"] != manifest["omitted_counts"]):
        raise ValueError("Runtime context does not match the Evaluation shard archive counts.")


def _verify_executions(items, count, index):
    if not isinstance(items, list) or len(items) != count:
        raise ValueError("Execution evidence does not match the Evaluation shard archive count.")
    for item in items:
        _execution(item)
        try:
            index.execute("INSERT INTO execution_id VALUES (?)", (item["id"],))
        except sqlite3.IntegrityError as error:
            raise ValueError("Duplicate execution ID across Evaluation runtime shards.") from error


def _create_context_index(index):
    index.executescript("""
        CREATE TABLE call_id(id TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE call_owner(record_id TEXT PRIMARY KEY, call_id TEXT NOT NULL, system_id TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE message(
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE, system_id TEXT NOT NULL,
            position INTEGER NOT NULL, sender_id TEXT NOT NULL, sequence INTEGER NOT NULL,
            UNIQUE(system_id, position), UNIQUE(sender_id, sequence)
        ) WITHOUT ROWID;
    """)


def _verify_calls(index, calls):
    for item in calls:
        references = _call(item)
        try:
            index.execute("INSERT INTO call_id VALUES (?)", (item["id"],))
            index.executemany("INSERT INTO call_owner VALUES (?,?,?)",
                              ((identity, item["id"], item["system_id"]) for identity in references))
        except sqlite3.IntegrityError as error:
            raise ValueError("Duplicate call ID or conflicting record ownership across runtime shards.") from error


def _verify_records(index, records):
    for item in records:
        _shape(item, ("id", "system_id", "position", "wall_time", "message_id", "sender_id", "sequence", "payload_type",
                      "call_id", "measurement_ids", "envelope_blob", "envelope_json"), "system record")
        identity = item["id"]
        _text(identity)
        owner = index.execute("SELECT call_id,system_id FROM call_owner WHERE record_id=?", (identity,)).fetchone()
        _record(item, {identity: owner} if owner is not None else {})
        try:
            index.execute("INSERT INTO message VALUES (?,?,?,?,?,?)", (identity, item["message_id"], item["system_id"],
                          item["position"], item["sender_id"], item["sequence"]))
        except (sqlite3.IntegrityError, OverflowError) as error:
            raise ValueError("Duplicate or invalid system record identity across runtime shards.") from error


def _verify_part(items, entry, manifest, index):
    kind = entry["kind"]
    if kind == "context":
        _verify_context(items, manifest)
        return
    if not isinstance(items, list) or len(items) != entry["count"]:
        raise ValueError("Evidence does not match the Evaluation shard archive count.")
    if kind == "calls":
        _verify_calls(index, items)
    elif kind == "system_records":
        _verify_records(index, items)
    else:
        _verify_executions(items, entry["count"], index)


def _read(path, selected):
    directory = Path(path).expanduser()
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("Evaluation runtime shards require an ordinary directory.")
    manifest = _canonical(_read_file(directory / _MANIFEST, _MANIFEST_LIMIT))
    _validate_manifest(manifest)
    entries = manifest["shards"]
    _verify_inventory(directory, entries)
    if selected is not None and (type(selected) is not int or not 1 <= selected <= len(entries)):
        raise ValueError("Choose an Evaluation runtime shard number listed by inspect.")
    selected_payload = None
    paged = manifest["format"] == PAGED_FORMAT
    try:
        with _scratch_index() as index:
            index.execute("CREATE TABLE execution_id(id TEXT PRIMARY KEY) WITHOUT ROWID")
            if paged:
                _create_context_index(index)
            for entry in entries:
                payload = _read_file(directory / _part_name(entry["number"]), entry["size"])
                if {key: entry[key] for key in ("size", "sha256")} != _checksums(payload):
                    raise ValueError("Evaluation runtime shard failed its checksum verification.")
                items = _canonical(payload)
                _verify_part(items, entry, manifest, index)
                if entry["number"] == selected:
                    selected_payload = payload
                del items, payload
            if paged and index.execute("""SELECT 1 FROM call_owner o LEFT JOIN message m ON m.id=o.record_id
                                          WHERE m.id IS NULL LIMIT 1""").fetchone() is not None:
                raise ValueError("Evaluation runtime archive has missing owned call records.")
    except (ArithmeticError, KeyError, TypeError, UnicodeError, RecursionError) as error:
        raise ValueError("Malformed Evaluation runtime shard evidence.") from error
    return _metadata(manifest), selected_payload


def inspect(path):
    """Verify all shards and return the runtime archive inventory."""
    return _read(path, None)[0]


def read_shard(path, number):
    """Return one exact canonical shard after verifying the entire offline archive."""
    if type(number) is not int:
        raise ValueError("Choose an Evaluation runtime shard number listed by inspect.")
    return _read(path, number)[1]
