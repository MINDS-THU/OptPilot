"""Bounded read-only author views of a run's shared system connections.

The selected run owns each connection. Message metadata follows the existing
system/Environment stream visibility rule; controls and operations remain local
to that run. No payloads, native controls, session bindings or credentials are
read. These saved facts are not a fresh provider attestation or program API.
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
import math
import re
import sqlite3

from ._experiment_store import read_database
from .definition_store import _read_record

_KINDS = ("connection", "record", "control", "operation")
_BYTES = 4096
_DEFINITION_BYTES = 256 * 1024
_SQL_STEPS = 2000000
_VERSION = re.compile(r"v-[0-9a-f]{64}\Z")


class _QueryTooLarge(Exception):
    pass


def _text(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Expected a nonempty shared record identity without NUL.")
    try:
        if len(value.encode("utf-8")) > _BYTES:
            raise _QueryTooLarge
    except UnicodeError as error:
        raise ValueError("Invalid shared record UTF-8.") from error
    return value


def _time(value, *, nullable=False):
    if value is None and nullable:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 2**53 - 1:
        raise ValueError("Invalid saved shared timestamp.")
    return value


def _integer(value, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid saved shared integer.")
    return str(value)


def _boundary(raw):
    if raw is None:
        return None
    _text(raw)
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("Duplicate saved boundary field.")
            value[key] = item
        return value
    def invalid(_):
        raise ValueError("Invalid saved boundary number.")
    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_float=Decimal, parse_constant=invalid)
    except (RecursionError, UnicodeError) as error:
        raise ValueError("Invalid saved shared boundary.") from error
    if not isinstance(value, dict) or set(value) != {"position", "wall_time", "system_time"}:
        raise ValueError("Invalid saved shared boundary fields.")
    _integer(value["position"])
    for name in ("wall_time", "system_time"):
        number = value[name]
        if name == "system_time" and number is None:
            continue
        if type(number) not in (int, Decimal) or (isinstance(number, Decimal) and not number.is_finite()):
            raise ValueError("Invalid saved shared boundary clock.")
    return raw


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
                raise _QueryTooLarge from error
            raise
        finally:
            db.set_progress_handler(None, 0)


def _definition(db, version, kind):
    size = db.execute("SELECT length(CAST(spec AS BLOB)) FROM versions WHERE id=?", (version,)).fetchone()
    if size is None:
        raise ValueError("Unknown fixed shared definition.")
    if size[0] > _DEFINITION_BYTES:
        raise _QueryTooLarge
    record = _read_record(db, version)[1]
    if record["kind"] != kind:
        raise ValueError("Wrong shared definition kind.")
    return record["document"]


def _columns(db, source, columns, where, arguments):
    # Size each allowlisted expression in SQL before loading authored text.
    sizes = ",".join(f"COALESCE(length(CAST({expression} AS BLOB)),0)" for expression in columns.values())
    size = db.execute(f"SELECT {sizes} FROM {source} WHERE {where}", arguments).fetchone()
    if size is None:
        raise ValueError("Unknown shared record in this selection.")
    if any(value > _BYTES for value in size):
        raise _QueryTooLarge
    selection = ",".join(f"{expression} AS {name}" for name, expression in columns.items())
    return dict(db.execute(f"SELECT {selection} FROM {source} WHERE {where}", arguments).fetchone())


def _connection(db, run, identity, environments):
    value = _columns(db, "evaluation_connections c JOIN evaluation_systems s USING(system_id)", {
        "id": "c.connection_id", "system_id": "c.system_id", "environment_version": "c.environment_version",
        "clock_mode": "s.clock_mode", "opened_at": "c.opened_at", "disconnected_at": "c.disconnected_at",
        "termination_confirmed_at": "c.termination_confirmed_at", "boundary_json": "s.boundary_json",
    }, "c.connection_id=? AND c.evaluation_run_id=?", (identity, run))
    if value["environment_version"] not in environments:
        raise ValueError("Connection Environment is outside this fixed Evaluation.")
    for key in ("id", "system_id", "environment_version"):
        _text(value[key])
    if value["clock_mode"] not in ("external", "autonomous"):
        raise ValueError("Invalid saved shared clock mode.")
    for key in ("opened_at", "disconnected_at", "termination_confirmed_at"):
        _time(value[key], nullable=key != "opened_at")
    _boundary(value["boundary_json"])
    value["connection_count"] = db.execute("SELECT COUNT(*) FROM evaluation_connections WHERE system_id=?",
                                            (value["system_id"],)).fetchone()[0]
    if value["connection_count"] > 2**53 - 1:
        raise _QueryTooLarge
    return {"kind": "connection", **value}


def _query(kind, run, connection):
    if kind == "connection":
        return "evaluation_connections r", "r.evaluation_run_id=?", (run,)
    if kind == "record":
        return ("evaluation_message_records r JOIN evaluation_message_streams s ON s.sender_id=r.sender_id",
                "r.system_id=? AND s.system_id=r.system_id AND s.environment_version=?",
                (connection["system_id"], connection["environment_version"]))
    if kind == "control":
        return ("evaluation_control_assignments r JOIN evaluation_measurements m USING(measurement_id) "
                "JOIN evaluation_actors a ON a.run_id=r.actor_run_id",
                "m.connection_id=? AND m.evaluation_run_id=? AND a.evaluation_run_id=m.evaluation_run_id",
                (connection["id"], run))
    return ("evaluation_requests r", "r.channel='adapter' AND r.connection_id=? AND r.evaluation_run_id=? "
            "AND r.environment_version=? AND r.method IN ('advance','set_access','close')",
            (connection["id"], run, connection["environment_version"]))


def _metadata(db, kind, source, condition, arguments, rowid, run, environments):
    if kind == "connection":
        identity = _columns(db, source, {"id": "r.connection_id"}, condition + " AND r.rowid=?", (*arguments, rowid))["id"]
        return _connection(db, run, identity, environments)
    if kind == "record":
        columns = {"id": "r.record_id", **{key: "r." + key for key in (
            "sender_id", "message_id", "position", "sequence", "wall_time", "payload_type", "call_id", "request_id")}}
    elif kind == "control":
        columns = {"id": "r.assignment_id", **{key: "r." + key for key in (
            "measurement_id", "actor_run_id", "source_key", "revision", "active", "pending_journal_id", "confirmed_boundary_json")}}
    else:
        sizes = db.execute(f"SELECT COALESCE(length(CAST(r.terminal_json AS BLOB)),0), "
                           f"length(CAST(r.progress_json AS BLOB)) FROM {source} WHERE {condition} AND r.rowid=?",
                           (*arguments, rowid)).fetchone()
        if any(size > _DEFINITION_BYTES for size in sizes):
            raise _QueryTooLarge
        columns = {"id": "r.journal_id", **{key: "r." + key for key in ("method", "request_id", "accepted_at", "terminal_at")},
            "outcome": "json_extract(r.terminal_json,'$.outcome')",
            "recorded_confirmation": "CASE WHEN r.method='advance' AND json_type(r.progress_json,'$.system_advance')='object' "
                "THEN 'system_advance' WHEN r.method='set_access' AND json_extract(r.progress_json,'$.control_change.confirmed')=1 "
                "THEN 'control_change' ELSE NULL END",
            "boundary_json": "CASE WHEN r.method='advance' AND json_extract(r.terminal_json,'$.outcome')='ok' "
                "THEN json_extract(r.terminal_json,'$.value') WHEN r.method='set_access' "
                "THEN json_extract(r.terminal_json,'$.value.boundary') ELSE NULL END"}
    value = _columns(db, source, columns, condition + " AND r.rowid=?", (*arguments, rowid))
    for name, item in value.items():
        if item is not None and name not in ("wall_time", "accepted_at", "terminal_at", "position", "sequence", "revision", "active"):
            _text(item)
    for name in ("position", "sequence", "revision"):
        if name in value:
            value[name] = _integer(value[name], minimum=0 if name == "revision" else 1)
    for name in ("wall_time", "accepted_at", "terminal_at"):
        if name in value:
            _time(value[name], nullable=name == "terminal_at")
    for name in ("boundary_json", "confirmed_boundary_json"):
        if name in value:
            _boundary(value[name])
    if kind == "control":
        if type(value["active"]) is not int or value["active"] not in (0, 1):
            raise ValueError("Invalid saved control state.")
        value["active"] = bool(value["active"])
    if kind == "operation" and value["outcome"] not in (None, "ok", "unsupported", "rejected", "failed"):
        raise ValueError("Invalid saved operation outcome.")
    return {"kind": kind, **value}


def evaluation_shared_page(store, evaluation_version, evaluation_run_id, *, kind, connection_id=None, limit=10, cursor=None):
    """Inspect saved metadata, freezing page membership rather than mutable state."""
    from .evaluation_queries import _cursor, _decode, _limit, _scope, _INVALID_CURSOR
    try:
        _text(evaluation_version)
        _text(evaluation_run_id)
        if not _VERSION.fullmatch(evaluation_version):
            raise ValueError("Expected a fixed Evaluation version.")
        if not isinstance(kind, str) or kind not in _KINDS:
            raise ValueError("Unknown shared record kind.")
        if kind == "connection":
            if connection_id is not None:
                raise ValueError("Connection pages do not accept a connection filter.")
        else:
            _text(connection_id)
    except _QueryTooLarge as error:
        raise ValueError("Shared query identity exceeds the byte limit.") from error
    _limit(limit, 10, "limit")
    scope = {"evaluation_version": evaluation_version, "evaluation_run_id": evaluation_run_id,
             "kind": kind, "connection_id": connection_id}
    binding = _scope(store, "shared", scope)
    previous = _decode(cursor, binding)
    try:
        with _reader(store) as db:
            document = _definition(db, evaluation_version, "Evaluation")
            if db.execute("SELECT 1 FROM evaluation_runs WHERE id=? AND evaluation_version=?",
                          (evaluation_run_id, evaluation_version)).fetchone() is None:
                raise ValueError("Unknown Evaluation run for this fixed version.")
            environments = set(document["spec"]["environments"].values())
            connection = None if kind == "connection" else _connection(db, evaluation_run_id, connection_id, environments)
            source, condition, arguments = _query(kind, evaluation_run_id, connection)
            current = db.execute(f"SELECT COALESCE(MAX(r.rowid),0) FROM {source} WHERE {condition}", arguments).fetchone()[0]
            watermark = previous["watermark"] if previous else current
            if previous:
                for boundary in {watermark, previous["last"]}:
                    if db.execute(f"SELECT 1 FROM {source} WHERE {condition} AND r.rowid=?", (*arguments, boundary)).fetchone() is None:
                        raise ValueError(_INVALID_CURSOR)
            end = min(watermark, previous["last"] - 1) if previous else watermark
            rows = db.execute(f"SELECT r.rowid FROM {source} WHERE {condition} AND r.rowid<=? ORDER BY r.rowid DESC LIMIT ?",
                              (*arguments, end, limit + 1)).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            items = [_metadata(db, kind, source, condition, arguments, row[0], evaluation_run_id, environments) for row in rows]
            return {"status": "available", **scope, "page": {"items": items, "limit": limit, "has_more": more,
                    "next_cursor": _cursor(binding, watermark, rows[-1][0]) if more else None}}
    except _QueryTooLarge:
        return {"status": "query_too_large", **scope}
