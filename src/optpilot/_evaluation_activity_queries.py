"""Bounded, read-only author inspection of Evaluation activity.

Only state, result, boundaries and associated IDs are exposed. Blob inputs,
backend bindings, provider configuration and credentials are never selected.
These local author APIs are not a program authorization boundary.
"""

from __future__ import annotations

import hashlib
import json

from ._content_identity import canonical_json_bytes
from ._evaluation_store import text
from ._experiment_store import read_database


_METADATA_BYTES = 4096
_DETAIL_BYTES = 256 * 1024
_GRAPH_NODES = 4096
_GRAPH_LINKS = 8192
_GRAPH_BYTES = 4 * 1024 * 1024
_GRAPH_STEPS = 65536
_GRAPH_DEPTH = 128
_TABLES = {"call": "evaluation_calls", "execution": "evaluation_executions",
           "measurement": "evaluation_measurements"}
_IDS = {kind: kind + "_id" for kind in _TABLES}
_FIELDS = {
    "call": ("actor_run_id", "measurement_id", "submission_id", "operation", "request_id"),
    "execution": ("backend_id", "submission_id", "backend_execution_id"),
    "measurement": ("participant", "purpose", "task_instance_version", "candidate_version",
                    "candidate_run_id", "connection_id", "status"),
}
_DETAIL_FIELDS = {
    "call": ("state_json", "record_ids_json", "execution_ids_json", "assignment_id"),
    "execution": ("state_json", "result_json", "links_json", "cause_journal_id"),
    "measurement": ("start_json", "end_json", "closing_reason", "context_computation_id",
                    "condition_records_json", "record_ids_json", "execution_use_json", "issues_json"),
}


class _QueryTooLarge(Exception):
    pass


def _arguments(evaluation_version, evaluation_run_id, kind):
    for label, value in (("evaluation_version", evaluation_version), ("evaluation_run_id", evaluation_run_id)):
        text(value, label)
        if len(value.encode("utf-8")) > _METADATA_BYTES:
            raise ValueError(f"{label} exceeds the metadata byte limit.")
    if not isinstance(kind, str) or kind not in _TABLES:
        raise ValueError("kind must be call, execution or measurement.")
    return {"evaluation_version": evaluation_version, "evaluation_run_id": evaluation_run_id, "kind": kind}


def _validate_scope(db, version, run):
    from .evaluation_queries import _evaluation_definition

    size = db.execute("SELECT length(CAST(spec AS BLOB)) FROM versions WHERE id=?", (version,)).fetchone()
    if size is not None and size[0] > _GRAPH_BYTES:
        raise _QueryTooLarge
    _evaluation_definition(db, version)
    if db.execute("SELECT 1 FROM evaluation_runs WHERE id=? AND evaluation_version=?", (run, version)).fetchone() is None:
        raise ValueError("Unknown Evaluation run for this fixed version.")


def _bounded_columns(columns):
    selected = []
    for name in columns:
        size = f"length(CAST({name} AS BLOB))"
        selected += [f"CASE WHEN {size}<={_METADATA_BYTES} THEN {name} ELSE NULL END AS {name}",
                     f"COALESCE({size}>{_METADATA_BYTES},0) AS _large_{name}"]
    return ",".join(selected)


def _metadata(db, kind, rowid, *, shared=False):
    columns = [_IDS[kind], *_FIELDS[kind]]
    if kind != "measurement":
        columns.append("state_json")
    if kind == "execution":
        columns.append("result_json")
    row = db.execute(
        f"SELECT created_at,updated_at,{_bounded_columns(columns)} FROM {_TABLES[kind]} WHERE rowid=?", (rowid,),
    ).fetchone()
    result = {"kind": kind, "id": row[_IDS[kind]], "created_at": row["created_at"], "updated_at": row["updated_at"]}
    unavailable = ["id"] if row["_large_" + _IDS[kind]] else []
    for name in _FIELDS[kind]:
        result[name] = row[name]
        if row["_large_" + name]:
            unavailable.append(name)
    if kind == "execution":
        result["shared"] = shared
    if kind != "measurement":
        objects = {}
        for name in ("state_json", "result_json") if kind == "execution" else ("state_json",):
            try:
                value = json.loads(row[name]) if row[name] is not None else None
            except (ValueError, RecursionError):
                value = None
            objects[name] = value if isinstance(value, dict) else {}
        for name in ("status", "uncertainty", "result_status"):
            source, key = ("result_json", "status") if kind == "execution" and name == "result_status" else ("state_json", name)
            value = objects[source].get(key)
            valid = type(value) is bool if name == "uncertainty" else isinstance(value, str)
            result[name] = value if valid else None
            if not valid:
                unavailable.append(name)
    if unavailable:
        result["metadata_unavailable"] = unavailable
    return result


class _ExecutionGraph:
    """Resolve all owners of selected executions and their link targets."""

    def __init__(self, db, roots=None):
        self.db = db
        self.steps = 0
        self.nodes = self._load(roots)
        self._resolve()

    def _load(self, roots):
        size_sql = """length(CAST(execution_id AS BLOB))+length(CAST(links_json AS BLOB))+
                      COALESCE(length(CAST(cause_journal_id AS BLOB)),0)"""
        read_sql = "SELECT rowid,execution_id,links_json,cause_journal_id FROM evaluation_executions"
        nodes = {}
        link_count = 0

        def save(row):
            nonlocal link_count
            try:
                links = json.loads(row["links_json"])
            except (ValueError, RecursionError) as error:
                raise ValueError("Invalid saved execution links.") from error
            if not isinstance(links, list):
                raise ValueError("Execution links must be an array.")
            link_count += len(links)
            if link_count > _GRAPH_LINKS:
                raise _QueryTooLarge
            for link in links:
                if not isinstance(link, dict) or set(link) != {"kind", "id"}:
                    raise ValueError("Invalid execution record link.")
                text(link["id"], "RecordLink.id")
                if not isinstance(link["kind"], str):
                    raise ValueError("Unknown execution record link kind.")
            nodes[row["execution_id"]] = {"rowid": row["rowid"], "links": links,
                                           "cause": row["cause_journal_id"], "owners": set(), "edges": []}

        if roots is None:
            size = self.db.execute(f"""SELECT COUNT(*),COALESCE(SUM(bytes),0) FROM (
                SELECT {size_sql} AS bytes FROM evaluation_executions ORDER BY rowid LIMIT ?)""",
                (_GRAPH_NODES + 1,)).fetchone()
            if size[0] > _GRAPH_NODES or size[1] > _GRAPH_BYTES:
                raise _QueryTooLarge
            for row in self.db.execute(read_sql + " ORDER BY rowid"):
                save(row)
            return nodes

        pending = set(roots)
        remaining_bytes = _GRAPH_BYTES
        while pending:
            identity = pending.pop()
            if len(nodes) >= _GRAPH_NODES:
                raise _QueryTooLarge
            size = self.db.execute(f"SELECT {size_sql} FROM evaluation_executions WHERE execution_id=?",
                                   (identity,)).fetchone()
            if size is None:
                raise ValueError("Invalid linked execution.")
            remaining_bytes -= size[0]
            if remaining_bytes < 0:
                raise _QueryTooLarge
            row = self.db.execute(read_sql + " WHERE execution_id=?", (identity,)).fetchone()
            save(row)
            pending.update(link["id"] for link in nodes[identity]["links"]
                           if link["kind"] == "execution" and link["id"] not in nodes)
        return nodes

    def _resolve(self):
        digest = hashlib.sha256()
        for identity, node in sorted(self.nodes.items(), key=lambda entry: entry[1]["rowid"]):
            digest.update(canonical_json_bytes([node["rowid"], identity, node["links"], node["cause"]]))
            explicit = set()
            for link in node["links"]:
                kind, target = link["kind"], link["id"]
                if kind == "execution":
                    if target not in self.nodes or target == identity:
                        raise ValueError("Invalid linked execution.")
                    node["edges"].append(target)
                else:
                    owner = self._owner(kind, target)
                    node["owners"].add(owner)
                    if kind == "evaluation_run":
                        explicit.add(owner)
                    digest.update(canonical_json_bytes([kind, target, owner]))
            node["explicit"] = explicit
            node["cause_owner"] = None
            if node["cause"] is not None:
                owner = self._cause_owner(node["cause"])
                node["cause_owner"] = owner
                digest.update(canonical_json_bytes(["cause", node["cause"], owner]))
        self.digest = digest.hexdigest()
        self.owners = {}
        for identity in self.nodes:
            owners, linked_owners, seen, pending = set(), set(), set(), [(identity, 0)]
            while pending:
                target, depth = pending.pop()
                if target in seen:
                    continue
                node = self.nodes[target]
                self.steps += 1 + len(node["edges"]) + len(node["owners"]) + (node["cause_owner"] is not None)
                if self.steps > _GRAPH_STEPS or depth > _GRAPH_DEPTH:
                    raise _QueryTooLarge
                seen.add(target)
                owners.update(node["owners"])
                linked_owners.update(node["owners"])
                if node["cause_owner"] is not None:
                    owners.add(node["cause_owner"])
                    # The root's own cause cannot establish its membership in
                    # its links, including when a cycle points back to it.
                    if target != identity:
                        linked_owners.add(node["cause_owner"])
                pending.extend((edge, depth + 1) for edge in node["edges"])
            cause_owner = self.nodes[identity]["cause_owner"]
            if cause_owner is not None and linked_owners and cause_owner not in linked_owners:
                raise ValueError("Execution cause and linked records have different Evaluation owners.")
            self.owners[identity] = owners
        for identity, node in self.nodes.items():
            if node["explicit"] and not self.owners[identity] <= node["explicit"]:
                raise ValueError("Execution links disagree with their explicit Evaluation owners.")

    def _owner(self, kind, identity):
        sql = {
            "evaluation_run": "SELECT id FROM evaluation_runs WHERE id=?",
            "program_run": "SELECT evaluation_run_id FROM evaluation_actors WHERE run_id=? AND managed=0",
            "measurement": "SELECT evaluation_run_id FROM evaluation_measurements WHERE measurement_id=?",
            "call": """SELECT m.evaluation_run_id FROM evaluation_calls c
                JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
                JOIN evaluation_actors a ON a.run_id=c.actor_run_id
                WHERE c.call_id=? AND a.evaluation_run_id=m.evaluation_run_id""",
        }.get(kind)
        if sql is None:
            raise ValueError("Unknown execution record link kind.")
        row = self.db.execute(sql, (identity,)).fetchone()
        if row is None:
            raise ValueError("Unknown or inconsistent execution record owner.")
        if len(row[0].encode("utf-8")) > _METADATA_BYTES:
            raise _QueryTooLarge
        return row[0]

    def _cause_owner(self, identity):
        row = self.db.execute("""SELECT r.evaluation_run_id,r.actor_run_id,a.evaluation_run_id AS actor_owner
            FROM evaluation_requests r LEFT JOIN evaluation_actors a ON a.run_id=r.actor_run_id
            WHERE r.journal_id=?""", (identity,)).fetchone()
        if row is None or (row["actor_run_id"] is not None and row["evaluation_run_id"] != row["actor_owner"]):
            raise ValueError("Unknown or inconsistent execution cause owner.")
        owner = row["evaluation_run_id"]
        if owner is not None and len(owner.encode("utf-8")) > _METADATA_BYTES:
            raise _QueryTooLarge
        return owner


def _condition(kind):
    if kind == "measurement":
        return "evaluation_run_id=?"
    return """EXISTS (SELECT 1 FROM evaluation_measurements m JOIN evaluation_actors a
        ON a.run_id=evaluation_calls.actor_run_id WHERE m.measurement_id=evaluation_calls.measurement_id
        AND m.evaluation_run_id=? AND a.evaluation_run_id=m.evaluation_run_id)"""


def _indexed_execution_activity(db):
    if db.execute("PRAGMA user_version").fetchone()[0] < 24:
        return False
    latest = db.execute("SELECT MAX(sequence) FROM evaluation_activity_execution_scope").fetchone()[0]
    return latest is not None and latest > _GRAPH_NODES


def _indexed_execution_page(db, store, scope, limit, cursor):
    from .evaluation_queries import _cursor, _decode, _scope, _INVALID_CURSOR

    version, run = scope["evaluation_version"], scope["evaluation_run_id"]
    # Resolve uncommon roots and their nested dependencies with the existing
    # graph limits. Direct roots are instead fetched by owner and sequence.
    exceptional = db.execute("""SELECT sequence,execution_id FROM evaluation_activity_execution_scope
        WHERE evaluation_run_id IS NULL ORDER BY sequence DESC LIMIT ?""", (_GRAPH_NODES + 1,)).fetchall()
    if len(exceptional) > _GRAPH_NODES:
        raise _QueryTooLarge
    graph = _ExecutionGraph(db, [row["execution_id"] for row in exceptional])
    members = {row["sequence"]: row["execution_id"] for row in exceptional if run in graph.owners[row["execution_id"]]}
    revision = db.execute("SELECT revision FROM evaluation_activity_execution_revision WHERE id=1").fetchone()[0]
    binding = _scope(store, "activity", [version, run, "execution", revision, graph.digest])
    previous = _decode(cursor, binding)
    if previous:
        watermark = previous["watermark"]
        end = min(watermark, previous["last"] - 1)
    else:
        latest = db.execute("""SELECT MAX(sequence) FROM evaluation_activity_execution_scope
            WHERE evaluation_run_id=?""", (run,)).fetchone()[0]
        end = watermark = max(latest or 0, max(members, default=0))
    anchors = []
    if previous:
        for boundary in {watermark, previous["last"]} - members.keys():
            anchor = db.execute("""SELECT execution_id FROM evaluation_activity_execution_scope
                WHERE evaluation_run_id=? AND sequence=?""", (run, boundary)).fetchone()
            if anchor is None:
                raise ValueError(_INVALID_CURSOR)
            anchors.append(anchor["execution_id"])
    direct = [tuple(row) for row in db.execute("""SELECT sequence,execution_id
        FROM evaluation_activity_execution_scope WHERE evaluation_run_id=? AND sequence<=?
        ORDER BY sequence DESC LIMIT ?""", (run, end, limit + 1))]
    selected = sorted(direct + [(sequence, identity) for sequence, identity in members.items() if sequence <= end],
                      reverse=True)[:limit + 1]
    more, rows = len(selected) > limit, selected[:limit]
    direct_graph = _ExecutionGraph(db, [*anchors, *(identity for sequence, identity in rows if sequence not in members)])
    if any(direct_graph.owners[identity] != {run} for identity in anchors):
        raise ValueError(_INVALID_CURSOR)
    items = []
    for sequence, identity in rows:
        resolved = graph if sequence in members else direct_graph
        owners = resolved.owners[identity]
        if resolved is direct_graph and owners != {run}:
            raise ValueError("Execution ownership index differs from its fixed links.")
        items.append(_metadata(db, "execution", resolved.nodes[identity]["rowid"], shared=len(owners) > 1))
    return {"items": items, "limit": limit, "has_more": more,
            "next_cursor": _cursor(binding, watermark, rows[-1][0]) if more else None}


def evaluation_activity_page(store, evaluation_version, evaluation_run_id, *, kind, limit=10, cursor=None):
    """Inspect activity metadata; insertion watermarks freeze page membership.

    Execution pages additionally bind the bounded ownership evidence.
    Appended ownership links invalidate the cursor and require a fresh page.
    Oversized graphs return ``query_too_large`` without a partial page.
    """
    from .evaluation_queries import _cursor, _decode, _limit, _scope, _INVALID_CURSOR

    scope = _arguments(evaluation_version, evaluation_run_id, kind)
    _limit(limit, 100, "limit")
    try:
        with read_database(store) as db:
            _validate_scope(db, evaluation_version, evaluation_run_id)
            if kind == "execution" and _indexed_execution_activity(db):
                return {"status": "available", **scope,
                        "page": _indexed_execution_page(db, store, scope, limit, cursor)}
            graph = _ExecutionGraph(db) if kind == "execution" else None
            binding = _scope(store, "activity", [evaluation_version, evaluation_run_id, kind, graph.digest if graph else None])
            previous = _decode(cursor, binding)
            if graph:
                members = sorted((node["rowid"], identity) for identity, node in graph.nodes.items()
                                 if evaluation_run_id in graph.owners[identity])
                current = members[-1][0] if members else 0
                watermark = previous["watermark"] if previous else current
                rows = [(rowid, identity) for rowid, identity in reversed(members)
                        if rowid <= watermark and (not previous or rowid < previous["last"])]
                if previous and not {watermark, previous["last"]} <= {row[0] for row in members}:
                    raise ValueError(_INVALID_CURSOR)
                rows = rows[:limit + 1]
            else:
                table, condition = _TABLES[kind], _condition(kind)
                current = db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table} WHERE {condition}", (evaluation_run_id,)).fetchone()[0]
                watermark = previous["watermark"] if previous else current
                if previous:
                    for boundary in {watermark, previous["last"]}:
                        if db.execute(f"SELECT 1 FROM {table} WHERE {condition} AND rowid=?", (evaluation_run_id, boundary)).fetchone() is None:
                            raise ValueError(_INVALID_CURSOR)
                rows = [(row[0], None) for row in db.execute(
                    f"SELECT rowid FROM {table} WHERE {condition} AND rowid<=? ORDER BY rowid DESC LIMIT ?",
                    (evaluation_run_id, min(watermark, previous["last"] - 1) if previous else watermark, limit + 1),
                )]
            more, rows = len(rows) > limit, rows[:limit]
            items = [_metadata(db, kind, rowid, shared=bool(graph and len(graph.owners[identity]) > 1)) for rowid, identity in rows]
            return {"status": "available", **scope, "page": {"items": items, "limit": limit, "has_more": more,
                    "next_cursor": _cursor(binding, watermark, rows[-1][0]) if more else None}}
    except _QueryTooLarge:
        return {"status": "query_too_large", **scope}


def _detail_object(db, kind, rowid, identity, max_bytes, *, omit_uses=False):
    fields = [name for name in _DETAIL_FIELDS[kind] if not (omit_uses and name == "execution_use_json")]
    size_sql = "+".join(f"COALESCE(length(CAST({name} AS BLOB)),0)" for name in fields)
    size = db.execute(f"SELECT {size_sql} FROM {_TABLES[kind]} WHERE rowid=?", (rowid,)).fetchone()[0]
    if size > max_bytes:
        return None
    row = db.execute(f"SELECT {','.join(fields)} FROM {_TABLES[kind]} WHERE rowid=?", (rowid,)).fetchone()
    # Embed saved JSON directly so that numeric precision survives both bridges.
    parts = []
    for name in fields:
        value = row[name]
        raw = value if name.endswith("_json") and value is not None else json.dumps(value, ensure_ascii=False)
        if name == "execution_use_json" and db.execute("PRAGMA user_version").fetchone()[0] >= 19:
            uses = []
            for use, in db.execute("""SELECT CASE WHEN length(CAST(use_json AS BLOB))<=? THEN use_json END
                    FROM evaluation_execution_uses WHERE measurement_id=? ORDER BY ordinal""", (max_bytes, identity)):
                if use is None:
                    return None
                size += len(use.encode("utf-8")) + bool(uses)
                if size > max_bytes:
                    return None
                uses.append(use)
            raw = "[" + ",".join(uses) + "]"
        parts.append(json.dumps(name.removesuffix("_json")) + ":" + raw)
    detail = "{" + ",".join(parts) + "}"
    return detail if len(detail.encode("utf-8")) <= max_bytes else None


def _measurement_use_page(db, store, rowid, response, max_bytes, cursor):
    from .evaluation_queries import _cursor, _decode, _scope, _INVALID_CURSOR

    identity = response["id"]
    binding = _scope(store, "measurement-uses", [
        response["evaluation_version"], response["evaluation_run_id"], identity, max_bytes,
    ])
    previous = _decode(cursor, binding)
    refused = {"status": "too_large", **response}
    summary = _detail_object(db, "measurement", rowid, identity, max_bytes, omit_uses=True)
    if summary is None:
        return refused
    # Freeze insertion membership. A still-open interval can acquire its end
    # between reads, just like other mutable activity states.
    start = previous["last"] if previous else 0
    remaining = max_bytes - len(summary.encode("utf-8")) - 2
    if db.execute("PRAGMA user_version").fetchone()[0] >= 19:
        total = db.execute("""SELECT COALESCE(MAX(ordinal),-1)+1 FROM evaluation_execution_uses
            WHERE measurement_id=?""", (identity,)).fetchone()[0]
        query = """SELECT ordinal,CASE WHEN length(CAST(use_json AS BLOB))<=? THEN use_json END
            FROM evaluation_execution_uses WHERE measurement_id=? AND ordinal>=? AND ordinal<?
            ORDER BY ordinal LIMIT 100"""
        params = (remaining, identity)
    else:
        # A read-only ledger may still store the array in one column. Bound
        # the source before asking SQLite to iterate it, without migrating it.
        size = db.execute("SELECT length(CAST(execution_use_json AS BLOB)) FROM evaluation_measurements WHERE rowid=?",
                          (rowid,)).fetchone()[0]
        if size > _DETAIL_BYTES:
            return refused
        total = db.execute("SELECT json_array_length(execution_use_json) FROM evaluation_measurements WHERE rowid=?",
                           (rowid,)).fetchone()[0]
        query = """SELECT j.key,CASE WHEN j.type='object' THEN j.value ELSE '' END
            FROM evaluation_measurements m,json_each(m.execution_use_json) j
            WHERE m.rowid=? AND j.key>=? AND j.key<? ORDER BY j.key LIMIT 100"""
        params = (rowid,)
    if previous:
        if previous["watermark"] > total or start >= previous["watermark"]:
            raise ValueError(_INVALID_CURSOR)
        total = previous["watermark"]
    if not 0 < total <= 2**53 - 1:
        return refused
    uses = []
    for ordinal, raw in db.execute(query, (*params, start, total)):
        if ordinal != start + len(uses):
            raise ValueError("Non-contiguous measurement execution uses.")
        if raw is None:
            break
        if raw == "":
            raise ValueError("Invalid saved measurement execution use.")
        remaining -= len(raw.encode("utf-8")) + (2 if uses else 0)
        if remaining < 0:
            break
        uses.append(raw)
    if not uses:
        return refused
    end = start + len(uses)
    return {"status": "paged", **response, "summary_json": summary, "uses_json": "[" + ",\n".join(uses) + "]",
            "first_use": start + 1, "use_count": len(uses), "total_uses": total,
            "next_cursor": _cursor(binding, total, end) if end < total else None}


def evaluation_activity_detail(store, evaluation_version, evaluation_run_id, *, kind, identity, max_bytes=65536,
                               page_execution_uses=False, cursor=None):
    """Read bounded JSON for one owned activity, with no blob or provider reads.

    ``max_bytes`` bounds the final UTF-8 ``detail_json`` including its keys.
    Shared executions expose only metadata. Numeric JSON remains text across
    bridges, preserving integers outside JavaScript's exact-number range.
    Opt in to pages for oversized measurements. Their summary and interval
    array share one UTF-8 budget. Each response is a fresh read-only snapshot.
    """
    from .evaluation_queries import _limit

    scope = _arguments(evaluation_version, evaluation_run_id, kind)
    text(identity, "identity")
    if len(identity.encode("utf-8")) > _METADATA_BYTES:
        raise ValueError("identity exceeds the metadata byte limit.")
    scope["id"] = identity
    _limit(max_bytes, _DETAIL_BYTES, "max_bytes")
    if (type(page_execution_uses) is not bool or (page_execution_uses and kind != "measurement")
            or (cursor is not None and not page_execution_uses)):
        raise ValueError("Execution-use pagination requires a measurement detail query.")
    try:
        with read_database(store) as db:
            _validate_scope(db, evaluation_version, evaluation_run_id)
            graph = None
            if kind == "execution":
                if _indexed_execution_activity(db):
                    if db.execute("SELECT 1 FROM evaluation_executions WHERE execution_id=?", (identity,)).fetchone() is None:
                        raise ValueError("Unknown activity for this Evaluation run.")
                    graph = _ExecutionGraph(db, [identity])
                else:
                    graph = _ExecutionGraph(db)
            if graph:
                node = graph.nodes.get(identity)
                if node is None or evaluation_run_id not in graph.owners[identity]:
                    raise ValueError("Unknown activity for this Evaluation run.")
                rowid, shared = node["rowid"], len(graph.owners[identity]) > 1
            else:
                row = db.execute(f"SELECT rowid FROM {_TABLES[kind]} WHERE {_IDS[kind]}=? AND {_condition(kind)}",
                                 (identity, evaluation_run_id)).fetchone()
                if row is None:
                    raise ValueError("Unknown activity for this Evaluation run.")
                rowid, shared = row[0], False
            metadata = _metadata(db, kind, rowid, shared=shared)
            response = {**scope, "metadata": metadata}
            if shared:
                return {"status": "scope_limited", **response}
            if cursor is None:
                detail = _detail_object(db, kind, rowid, identity, max_bytes)
                if detail is not None:
                    return {"status": "available", **response, "detail_json": detail}
            if page_execution_uses:
                return _measurement_use_page(db, store, rowid, response, max_bytes, cursor)
            return {"status": "too_large", **response}
    except _QueryTooLarge:
        return {"status": "query_too_large", **scope}
