"""Bounded author-side inspection of the Evaluation ledger.

Pages freeze insertion membership, not mutable state, and never select JSON
payloads. Report details load one exact revision within a byte budget. These are
local author APIs, not runtime authorization checks. The SDK
must apply its access policy before exposing any record or evidence to a program.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from ._content_identity import BlobRef, canonical_json_bytes
from ._evaluation_results import _report
from ._evaluation_store import json_copy, text
from ._experiment_store import database, read_database
from .definition_resources import _verify_bytes
from .definition_store import _read_record
from ._evaluation_activity_queries import (
    evaluation_activity_detail as evaluation_activity_detail,
    evaluation_activity_page as evaluation_activity_page,
)


_MAX_ROWID = 2**63 - 1
_METADATA_BYTES = 4096
_REPORT_BYTES = 256 * 1024
_INVALID_CURSOR = "Invalid cursor for this query. Refresh the first page."


def _limit(value, maximum, label):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{label} must be an integer between 1 and {maximum}.")


def _scope(store, kind, owner):
    value = ["evaluation-query/v1", str(Path(store).resolve()), kind, owner]
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(_INVALID_CURSOR)
        value[key] = item
    return value


def _decode(cursor, scope):
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 4096:
            raise ValueError(_INVALID_CURSOR)
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if (
            not isinstance(value, dict)
            or set(value) != {"v", "scope", "watermark", "last"}
            or type(value["v"]) is not int or value["v"] != 1
            or value["scope"] != scope
            or type(value["watermark"]) is not int
            or not 1 <= value["watermark"] <= _MAX_ROWID
            or type(value["last"]) is not int
            or not 1 <= value["last"] <= value["watermark"]
        ):
            raise ValueError(_INVALID_CURSOR)
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise ValueError(_INVALID_CURSOR) from error


def _cursor(scope, watermark, last):
    value = {"v": 1, "scope": scope, "watermark": watermark, "last": last}
    return base64.urlsafe_b64encode(canonical_json_bytes(value)).decode("ascii").rstrip("=")


def _projection(columns, numeric):
    selected = ["rowid AS _rowid"]
    for column in columns:
        if column in numeric:
            selected.append(column)
        else:
            # IDs and labels are authored strings too. Keep pathological values
            # out of bounded pages without returning a misleading truncated ID.
            size = f"length(CAST({column} AS BLOB))"
            selected.extend((
                f"CASE WHEN {size}<={_METADATA_BYTES} THEN {column} ELSE NULL END AS {column}",
                f"COALESCE({size}>{_METADATA_BYTES},0) AS _large_{column}",
            ))
    return ",".join(selected)


def _evaluation_definition(db, ref):
    _, definition = _read_record(db, ref)
    if definition["kind"] != "Evaluation":
        raise ValueError(f"Expected Evaluation, found {definition['kind']} at {ref!r}.")
    return definition["document"]


def _page(store, *, table, kind, columns, numeric=(), owner=None, run_evaluation=None,
          read_only=False, limit, cursor):
    _limit(limit, 500, "limit")
    if owner is not None:
        text(owner[1], owner[0])
    scope = _scope(store, kind, owner)
    previous = _decode(cursor, scope)
    where = "1" if owner is None else f"{owner[0]}=?"
    arguments = [] if owner is None else [owner[1]]
    version_filter = owner is not None and owner[0] == "evaluation_version"
    opener = read_database if version_filter or read_only else database
    with opener(store) as db:
        if version_filter:
            _evaluation_definition(db, owner[1])
        elif not read_only:
            db.execute("BEGIN")
        if run_evaluation is not None:
            run_id, evaluation_version = run_evaluation
            _evaluation_definition(db, evaluation_version)
            if db.execute(
                "SELECT 1 FROM evaluation_runs WHERE id=? AND evaluation_version=?",
                (run_id, evaluation_version),
            ).fetchone() is None:
                raise ValueError(
                    f"Unknown Evaluation run {run_id!r} for fixed version {evaluation_version!r}."
                )
        if owner is not None and not version_filter:
            owner_table, key = (
                ("evaluation_runs", "id") if owner[0] == "evaluation_run_id"
                else ("evaluation_systems", "system_id")
            )
            if db.execute(f"SELECT 1 FROM {owner_table} WHERE {key}=?", (owner[1],)).fetchone() is None:
                raise ValueError(f"Unknown {owner[0]} {owner[1]!r}.")
        current = db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table} WHERE {where}", arguments).fetchone()[0]
        watermark = previous["watermark"] if previous else current
        if previous:
            if watermark > current:
                raise ValueError(_INVALID_CURSOR)
            for boundary in {watermark, previous["last"]}:
                if db.execute(f"SELECT 1 FROM {table} WHERE {where} AND rowid=?",
                              [*arguments, boundary]).fetchone() is None:
                    raise ValueError(_INVALID_CURSOR)
        conditions, parameters = [where, "rowid<=?"], [*arguments, watermark]
        if previous:
            conditions.append("rowid<?")
            parameters.append(previous["last"])
        rows = db.execute(
            f"SELECT {_projection(columns, numeric)} FROM {table} "
            f"WHERE {' AND '.join(conditions)} ORDER BY rowid DESC LIMIT ?",
            [*parameters, limit + 1],
        ).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        items = []
        for row in rows:
            item = {column: row[column] for column in columns}
            unavailable = [column for column in columns if column not in numeric and row["_large_" + column]]
            if unavailable:
                item["metadata_unavailable"] = unavailable
            items.append(item)
        return {
            kind: items,
            "limit": limit,
            "has_more": more,
            "next_cursor": _cursor(scope, watermark, rows[-1]["_rowid"]) if more else None,
        }


def evaluation_page(store, *, evaluation_version=None, limit=50, cursor=None):
    """Page launch/admission facts, optionally for one fixed Evaluation version.

    The filter verifies the saved Evaluation identity and scopes the cursor.
    RuntimeSettings and execution resolutions are excluded from the result.
    """
    return _page(
        store, table="evaluation_runs", kind="evaluations", limit=limit, cursor=cursor,
        owner=("evaluation_version", evaluation_version) if evaluation_version is not None else None,
        columns=("id", "evaluation_version", "allocated_at", "admitted_at", "launch_rejected_at",
                 "activity_ended_at", "sealed_at", "procedure_run_id", "report_revision"),
        numeric=("allocated_at", "admitted_at", "launch_rejected_at", "activity_ended_at",
                 "sealed_at", "report_revision"),
    )


def evaluation_report(store, evaluation_version, evaluation_run_id, *, revision):
    """Read exactly one frozen report revision for a saved Evaluation run.

    The size check and report integrity checks share the same read-only
    snapshot. The combined frozen rows and saved result may be at most 256 KiB.
    """
    _validate_report_query(evaluation_run_id, revision)
    with read_database(store) as db:
        return _evaluation_report(db, evaluation_version, evaluation_run_id, revision=revision)


def _validate_report_query(evaluation_run_id, revision):
    text(evaluation_run_id, "evaluation_run_id")
    if type(revision) is not int or revision <= 0:
        raise ValueError("Report revision must be a positive integer.")
    if revision > _MAX_ROWID:
        raise ValueError("Unknown report revision.")


def _evaluation_report(db, evaluation_version, evaluation_run_id, *, revision):
    _validate_report_query(evaluation_run_id, revision)
    definition = _evaluation_definition(db, evaluation_version)
    if db.execute("SELECT 1 FROM evaluation_runs WHERE id=? AND evaluation_version=?",
                  (evaluation_run_id, evaluation_version)).fetchone() is None:
        raise ValueError(f"Unknown Evaluation run {evaluation_run_id!r} for fixed version {evaluation_version!r}.")
    size = db.execute(
        """SELECT length(blobs.bytes) AS rows_size,
                  typeof(blobs.bytes) AS rows_type,
                  COALESCE(length(CAST(reports.result_json AS BLOB)), 0) AS result_size
           FROM evaluation_reports AS reports LEFT JOIN blobs ON blobs.id=reports.rows_blob
           WHERE reports.evaluation_run_id=? AND reports.revision=?""",
        (evaluation_run_id, revision),
    ).fetchone()
    if size is None:
        raise ValueError("Unknown report revision.")
    if size["rows_size"] is None:
        raise ValueError("The report's frozen rows are missing.")
    if size["rows_type"] != "blob":
        raise ValueError("The report's frozen rows are not bytes.")
    if size["rows_size"] + size["result_size"] > _REPORT_BYTES:
        return {"status": "too_large"}
    report = _report(db, evaluation_run_id, revision)

    rows, result = report["rows"], report["result"]
    if not isinstance(rows, list):
        raise ValueError("The report's frozen rows must be an array.")
    if "aggregate" not in definition["spec"]["report"]:
        if result is None or result.keys() != {"rows"}:
            raise ValueError("This Evaluation has no aggregate function.")
        aggregate = {"status": "not_configured"}
    elif result is None:
        aggregate = {"status": "pending"}
    elif result.keys() == {"rows", "aggregate"}:
        aggregate = {"status": "value", "value": result["aggregate"]}
    elif result.keys() == {"rows", "error"} and isinstance(result["error"], str):
        aggregate = {"status": "error", "message": result["error"]}
    else:
        raise ValueError("Saved report requires exactly one aggregate value or string error.")
    return {"status": "available", "report": {
        "revision": report["revision"], "triggered_at": report["triggered_at"], "finished_at": report["finished_at"],
        "rows": rows, "aggregate": aggregate,
    }}


def request_page(store, evaluation_run_id, *, evaluation_version=None, limit=50, cursor=None):
    """Page request metadata for one Evaluation run, without reading payloads.

    When ``evaluation_version`` is supplied, verify the run belongs to that
    fixed definition in the same read-only SQLite snapshot used for paging.
    """
    run_evaluation = None
    if evaluation_version is not None:
        text(evaluation_version, "evaluation_version")
        run_evaluation = (evaluation_run_id, evaluation_version)
    return _page(
        store, table="evaluation_requests", kind="requests", limit=limit, cursor=cursor,
        owner=("evaluation_run_id", evaluation_run_id),
        run_evaluation=run_evaluation, read_only=True,
        columns=("journal_id", "channel", "scope_id", "request_id", "evaluation_run_id", "actor_run_id",
                 "environment_version", "connection_id", "parent_journal_id", "step_key", "method",
                 "params_blob", "content_digest", "accepted_at", "terminal_at"),
        numeric=("accepted_at", "terminal_at"),
    )


def record_page(store, system_id, *, limit=100, cursor=None):
    """Page shared record metadata; envelope blobs require explicit evidence reads."""
    return _page(
        store, table="evaluation_message_records", kind="records", limit=limit, cursor=cursor,
        owner=("system_id", system_id),
        columns=("record_id", "system_id", "position", "wall_time", "message_id", "sender_id", "sequence",
                 "envelope_blob", "payload_type", "call_id", "request_id"),
        numeric=("position", "wall_time", "sequence"),
    )


def issue_page(store, *, evaluation_run_id=None, system_id=None, limit=50, cursor=None):
    """Page evidence issues for exactly one explicit Evaluation or system owner."""
    if (evaluation_run_id is None) == (system_id is None):
        raise ValueError("Choose exactly one of evaluation_run_id or system_id.")
    owner = ("evaluation_run_id", evaluation_run_id) if evaluation_run_id is not None else ("system_id", system_id)
    return _page(
        store, table="evaluation_evidence_issues", kind="issues", limit=limit, cursor=cursor, owner=owner,
        columns=("issue_id", "system_id", "sender_id", "evaluation_run_id", "kind", "evidence_blob", "recorded_at"),
        numeric=("recorded_at",),
    )


def read_evidence(store, blob_ref, *, max_bytes=65536):
    """Read verified canonical JSON, capped in SQL before bytes enter Python.

    The maximum requested budget is 256 KiB. Oversized evidence returns its
    claimed reference and stored size with verified=False; its bytes are not
    read or hashed. This API accepts BlobRef, not FileRef/DirectoryRef objects.
    """
    _limit(max_bytes, 262144, "max_bytes")
    BlobRef.parse(blob_ref)
    with database(store) as db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT typeof(bytes) AS storage_type, length(CAST(bytes AS BLOB)) AS size,
               CASE WHEN typeof(bytes)='blob' AND length(bytes)<=? THEN bytes ELSE NULL END AS payload
               FROM blobs WHERE id=?""", (max_bytes, blob_ref),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown evidence blob {blob_ref!r}.")
        if row["storage_type"] != "blob":
            raise ValueError(f"Stored evidence is not bytes: {blob_ref!r}.")
        result = {"ref": blob_ref, "size": row["size"], "verified": False}
        if row["payload"] is None:
            return {**result, "unavailable": "too-large"}
        payload = row["payload"]
        _verify_bytes(blob_ref, payload)
        try:
            value = json_copy(json.loads(payload))
            if canonical_json_bytes(value) != payload:
                raise ValueError("Stored JSON is not canonical.")
        except (TypeError, UnicodeError, ValueError, RecursionError) as error:
            raise ValueError(f"Invalid JSON evidence at {blob_ref!r}: {error}") from error
        return {**result, "verified": True, "value": value}
