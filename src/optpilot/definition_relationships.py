"""Bounded, read-only incoming relationships between fixed definitions.

Dependency and derivation indexes locate candidates. Each returned relationship
is checked against the original fixed definition before exposing metadata. This
author view never loads resource blobs or starts an authored program.
"""
from __future__ import annotations

from contextlib import contextmanager
import sqlite3

from ._experiment_store import DEFINITION_RECORD_FORMAT, read_database
from .definition_store import _read_record, _VERSION

_MAX_DEFINITION_BYTES = 256 * 1024
_METADATA_BYTES = 4096
_SQL_STEPS = 2000000


@contextmanager
def _reader(store):
    with read_database(store) as db:
        calls = 0

        def progress():
            nonlocal calls
            calls += 1
            return calls * 1000 > _SQL_STEPS

        db.set_progress_handler(progress, 1000)
        try:
            yield db
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error).lower():
                raise ValueError("Definition relationship query exceeds its work budget.") from error
            raise
        finally:
            db.set_progress_handler(None, 0)


def _definition(db, ref):
    if not isinstance(ref, str):
        raise ValueError("Expected a fixed definition version ID.")
    size = db.execute("SELECT length(CAST(spec AS BLOB)) FROM versions WHERE id=?", (ref,)).fetchone()
    if size is not None and size[0] > _MAX_DEFINITION_BYTES:
        raise ValueError("Definition exceeds the relationship inspection byte budget.")
    return _read_record(db, ref)


def definition_relation_page(store, ref, *, relation, limit=10, cursor=None):
    """Page definitions that reference, or derive directly from, one fixed ref.

    ``dependent`` follows declared definition references; ``derived`` follows
    saved base-version provenance. Pages freeze insertion membership. They do
    not claim to contain the whole project or transitive relationships.
    """
    from .evaluation_queries import _cursor, _decode, _INVALID_CURSOR, _limit, _scope

    _limit(limit, 50, "limit")
    if not isinstance(ref, str) or _VERSION.fullmatch(ref) is None:
        raise ValueError("Expected a fixed definition version ID.")
    if relation not in ("dependent", "derived"):
        raise ValueError("relation must be dependent or derived.")
    if cursor is not None and (not isinstance(cursor, str) or not 0 < len(cursor) <= 2048):
        raise ValueError(_INVALID_CURSOR)
    scope = _scope(store, "definition-relations", (ref, relation))
    previous = _decode(cursor, scope)
    join = ("version_edges e JOIN versions v ON v.id=e.source" if relation == "dependent"
            else "version_derivations e JOIN versions v ON v.id=e.version")
    owner = "e.target" if relation == "dependent" else "e.base"
    with _reader(store) as db:
        root_row, root = _definition(db, ref)
        candidate_bound = " AND v.rowid<=?" if previous else ""
        candidate_arguments = [ref, previous["watermark"]] if previous else [ref]
        oversized = db.execute(f"SELECT 1 FROM {join} WHERE {owner}=?{candidate_bound} "
                              "AND length(CAST(v.spec AS BLOB))>? LIMIT 1",
                              [*candidate_arguments, _MAX_DEFINITION_BYTES]).fetchone()
        if oversized:
            raise ValueError("Definition exceeds the relationship inspection byte budget.")
        # CASE is deliberately lazy: SQL may reorder WHERE conditions. Even a
        # later excluded row must never pass an oversized JSON value to the
        # parser. The preceding candidate scan reports an explicit size error
        # for members within the frozen watermark instead of omitting them.
        source = (f"SELECT v.rowid AS rowid,v.id AS ref FROM {join} WHERE {owner}=?{candidate_bound} "
                  "AND CASE WHEN length(CAST(v.spec AS BLOB))<=? "
                  "THEN json_extract(v.spec,'$.format') ELSE NULL END=?")
        arguments = [*candidate_arguments, _MAX_DEFINITION_BYTES, DEFINITION_RECORD_FORMAT]
        watermark = previous["watermark"] if previous else db.execute(
            f"SELECT COALESCE(MAX(rowid),0) FROM ({source})", arguments).fetchone()[0]
        if previous:
            for boundary in {watermark, previous["last"]}:
                if db.execute(f"SELECT 1 FROM ({source}) WHERE rowid=?", [*arguments, boundary]).fetchone() is None:
                    raise ValueError(_INVALID_CURSOR)
        bounds, parameters = "rowid<=?", [*arguments, watermark]
        if previous:
            bounds += " AND rowid<?"
            parameters.append(previous["last"])
        rows = db.execute(f"SELECT * FROM ({source}) WHERE {bounds} ORDER BY rowid DESC LIMIT ?",
                          [*parameters, limit + 1]).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        definitions = []
        for item in rows:
            row, record = _definition(db, item["ref"])
            derivation = db.execute("SELECT base FROM version_derivations WHERE version=?", (row["id"],)).fetchone()
            base = derivation[0] if derivation else None
            if relation == "dependent" and ref not in record["dependencies"]:
                raise ValueError("Saved dependency index differs from the fixed definition.")
            if relation == "derived" and (base != ref or record["id"] != root["id"]
                    or record["kind"] != root["kind"] or row["revision"] <= root_row["revision"]):
                raise ValueError("Saved derivation differs from its original artifact and base version.")
            value = {"ref": row["id"], "artifact_id": record["id"], "name": record["name"],
                     "kind": record["kind"], "revision": row["revision"], "base_ref": base}
            if (value["revision"] > 2**53 - 1 or any(len(text.encode("utf-8")) > _METADATA_BYTES
                    for key, text in value.items() if key != "revision" and text is not None)):
                raise ValueError("Definition relationship metadata exceeds its byte budget.")
            definitions.append(value)
        return {"root_ref": ref, "relation": relation, "definitions": definitions, "limit": limit,
                "has_more": more, "next_cursor": _cursor(scope, watermark, rows[-1]["rowid"]) if more else None}
