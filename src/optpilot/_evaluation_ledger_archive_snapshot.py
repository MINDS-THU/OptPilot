"""Build and validate a data-only SQLite projection of a sealed Evaluation."""

from contextlib import closing
import json
import os
from pathlib import Path
from sqlite3 import Row

from ._active_schemas import EVALUATION_ARCHIVE_APPLICATION_ID, EXPERIMENT_SCHEMA, _EVALUATION_EXECUTION_ACTIVITY_SCOPE
from ._database_migrations import _HISTORY, _expected, _objects, open_database, validate_schema
from ._definition_semantics import iter_resource_references, iter_version_references
from ._evaluation_ledger_archive_source import (
    _SCHEMA_VERSION, _selection, _shared_selection, SharedLedgerSelection,
)
from ._experiment_store import encode, transaction
from .definition_bundle import _credentials
from .definition_resources import _verify_bytes, validate_directory_manifest
from .definition_store import _read_record
from .definition_validation import DEFINITION_SCHEMA, require_definition_document


_BYTES_PER_VALUE = 64 * 1024 * 1024
_BYTES_PER_LEDGER = 512 * 1024 * 1024
_MAX_CONTENT_IDS = 65_536
_RESOURCE_CLASSES = {"File": "blob:sha256:", "Directory": "directory:sha256:"}
_NONCONTENT_JSON = {"backend_description_json"}


def _literal(token):
    raise ValueError(f"Nonfinite JSON constant {token!r} in Evaluation ledger evidence.")


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field in Evaluation ledger evidence.")
        value[key] = item
    return value


def _json(raw):
    try:
        return json.loads(raw, parse_constant=_literal, object_pairs_hook=_object)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError("Invalid JSON in Evaluation ledger evidence.") from error


class _Reader:
    def __init__(self, db):
        self.db = db
        self.remaining = _BYTES_PER_LEDGER
        self.layouts = {}

    def row(self, table, keys, values):
        if table not in self.layouts:
            columns = tuple(row[1] for row in self.db.execute(f"PRAGMA table_info({table})"))
            size = "+".join(f"COALESCE(length(CAST({name} AS BLOB)),0)" for name in columns)
            self.layouts[table] = columns, size
        columns, size = self.layouts[table]
        where = " AND ".join(f"{key}=?" for key in keys)
        length = self.db.execute(f"SELECT {size} FROM {table} WHERE {where}", values).fetchone()
        if length is None:
            raise ValueError(f"Missing Evaluation ledger content in {table}.")
        if length[0] > min(self.remaining, _BYTES_PER_VALUE):
            raise ValueError("Evaluation ledger payload exceeds its snapshot byte limit.")
        self.remaining -= length[0]
        return self.db.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {where}", values).fetchone()


def _insert(db, table, row):
    names = row.keys()
    db.execute(f"INSERT INTO {table}({','.join(names)}) VALUES({','.join('?' for _ in names)})", tuple(row))


def _fact_tables(selection):
    # These windows are immutable facts. Seed them before the actor/candidate
    # triggers can synthesize a replacement start in their insertion order.
    windows = "evaluation_wall_time_windows"
    yield windows, selection.tables[windows]
    for table, facts in selection.tables.items():
        if table != windows:
            yield table, facts


def _resource_ref(value):
    if set(value) != {"class", "ref"} or not isinstance(value["class"], str):
        return None
    prefix = _RESOURCE_CLASSES.get(value["class"])
    ref = value["ref"]
    if prefix is None:
        return None
    if not isinstance(ref, str) or not ref.startswith(prefix):
        raise ValueError("Evaluation ledger resource class and reference disagree.")
    return ref


def _fact_resources(payload):
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            ref = _resource_ref(value)
            if ref is not None:
                yield ref
                continue
            if set(value) == {"adapter", "config", "credentials"} and value["credentials"] != {}:
                raise ValueError("Evaluation ledger snapshot requires empty formal BackendBinding credentials.")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


class _Content:
    def __init__(self, reader, selection):
        self.reader = reader
        self.version_roots = set(selection.version_roots)
        self.evidence = set(selection.blob_roots)
        self.resources = set()
        self.versions = set()
        self.derivations = set()
        self.blobs = set()
        self.typed_versions = []

    def definition_references(self, document):
        _credentials(document)
        for _, ref, kinds in iter_version_references(document):
            self.typed_versions.append((ref, kinds))
            self.version_roots.add(ref)
        self.resources.update(resource["ref"] for _, resource in iter_resource_references(document))

    def facts(self, selection, output=None):
        for table, facts in _fact_tables(selection):
            for identity in facts.keys:
                row = self.reader.row(table, facts.key_columns, identity)
                for name in row.keys():
                    if name.endswith("_json") and name not in _NONCONTENT_JSON and row[name] is not None:
                        value = _json(row[name])
                        if table == "evaluation_runs" and name == "runtime_json":
                            runtime = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings", "spec": value}
                            require_definition_document(runtime)
                            self.definition_references(runtime)
                        else:
                            self.resources.update(_fact_resources(value))
                if output is not None:
                    _insert(output, table, row)

    def definitions(self, output=None):
        pending = sorted(self.version_roots, reverse=True)
        metadata, derivation_pairs = {}, []
        while pending:
            ref = pending.pop()
            if ref in self.versions:
                continue
            if len(self.versions) >= _MAX_CONTENT_IDS:
                raise ValueError("Evaluation ledger exceeds its definition count limit.")
            row = self.reader.row("versions", ("id",), (ref,))
            _, record = _read_record(self.reader.db, ref)
            metadata[ref] = record["id"], record["kind"], row["revision"]
            self.definition_references(record["document"])
            self.versions.add(ref)
            pending.extend(reversed(record["dependencies"]))
            base = self.reader.db.execute("SELECT base FROM version_derivations WHERE version=?", (ref,)).fetchone()
            if base is not None:
                pending.append(base[0])
                derivation_pairs.append((ref, base[0]))
                self.derivations.add(ref)
                derived = self.reader.row("version_derivations", ("version",), (ref,))
                if output is not None:
                    _insert(output, "version_derivations", derived)
            if output is not None:
                _insert(output, "versions", row)
        for ref, kinds in self.typed_versions:
            if metadata[ref][1] not in kinds:
                raise ValueError("Evaluation ledger definition dependency has an unexpected kind.")
        for ref, base in derivation_pairs:
            artifact, kind, revision = metadata[ref]
            prior_artifact, prior_kind, prior_revision = metadata[base]
            if (artifact, kind) != (prior_artifact, prior_kind) or revision <= prior_revision:
                raise ValueError("Evaluation ledger definition has inconsistent derivation provenance.")

    def payloads(self, output=None):
        pending = sorted(self.evidence | self.resources, reverse=True)
        while pending:
            ref = pending.pop()
            if ref in self.blobs:
                continue
            if len(self.blobs) >= _MAX_CONTENT_IDS:
                raise ValueError("Evaluation ledger exceeds its content count limit.")
            row = self.reader.row("blobs", ("id",), (ref,))
            if not isinstance(row["bytes"], bytes):
                raise ValueError("Evaluation ledger content is not stored as bytes.")
            _verify_bytes(ref, row["bytes"])
            if ref.startswith(_RESOURCE_CLASSES["Directory"]):
                if ref in self.evidence:
                    raise ValueError("Evaluation ledger evidence blob uses a directory reference.")
                manifest = _json(row["bytes"])
                validate_directory_manifest(manifest)
                if encode(manifest).encode("utf-8") != row["bytes"]:
                    raise ValueError("Evaluation ledger directory manifest is not canonical.")
                pending.extend(entry["blob"] for entry in manifest["entries"] if entry["kind"] == "file")
            elif ref in self.evidence:
                pending.extend(_fact_resources(_json(row["bytes"])))
            self.blobs.add(ref)
            if output is not None:
                _insert(output, "blobs", row)

    def trace(self, selection, output=None):
        self.facts(selection, output)
        self.definitions(output)
        self.payloads(output)


def _check_exact_rows(conn, selection, content):
    counts = {table: len(facts.keys) for table, facts in selection.tables.items()}
    counts.update(versions=len(content.versions), version_derivations=len(content.derivations),
                  blobs=len(content.blobs))
    derived = {
        "evaluation_activity_execution_scope", "evaluation_activity_execution_revision",
        "version_edges", "_optpilot_migrations",
    }
    for name, (kind, _) in _expected(EXPERIMENT_SCHEMA, _SCHEMA_VERSION).items():
        if kind != "table" or name in derived:
            continue
        expected = counts.get(name, 0)
        actual = conn.execute(f"SELECT count(*) FROM (SELECT 1 FROM {name} LIMIT ?)", (expected + 1,)).fetchone()[0]
        if actual != expected:
            raise ValueError(f"Evaluation ledger snapshot has unexpected rows in {name}.")
    dependencies = """SELECT version.id,edge.value FROM versions version,json_each(version.spec,'$.dependencies') edge
                       WHERE edge.type='text'"""
    _same_set(conn, "SELECT * FROM version_edges", dependencies, "version edges")
    expected_scope = f"SELECT execution_id,{_EVALUATION_EXECUTION_ACTIVITY_SCOPE} FROM evaluation_executions"
    _same_set(conn, "SELECT execution_id,evaluation_run_id FROM evaluation_activity_execution_scope",
              expected_scope, "execution activity scope")
    if [tuple(row) for row in conn.execute("SELECT * FROM evaluation_activity_execution_revision")] != [(1, 0)]:
        raise ValueError("Evaluation ledger snapshot has an unexpected execution activity revision.")
    executions = selection.tables["evaluation_executions"]
    if any((sequence, key[0]) != tuple(row) for (sequence, key), row in zip(
            enumerate(executions.keys, 1),
            conn.execute("SELECT sequence, execution_id FROM evaluation_activity_execution_scope ORDER BY sequence"))):
        raise ValueError("Evaluation ledger snapshot has an unexpected execution activity order.")
    # Migration 24 initializes this AUTOINCREMENT sequence even when no
    # execution has been inserted.
    expected_sequence = [("evaluation_activity_execution_scope", len(executions.keys))]
    if [tuple(row) for row in conn.execute("SELECT name,seq FROM sqlite_sequence LIMIT 2")] != expected_sequence:
        raise ValueError("Evaluation ledger snapshot has an unexpected SQLite sequence.")


def _same_set(conn, left, right, label):
    if conn.execute(f"{left} EXCEPT {right}").fetchone() or conn.execute(f"{right} EXCEPT {left}").fetchone():
        raise ValueError(f"Evaluation ledger snapshot has inconsistent {label}.")


def validate_snapshot(conn, *, run_id=None, shared=False, runs=None):
    """Keep the supplied connection query-only and return its verified selection."""
    conn.row_factory = Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    if not conn.in_transaction:
        conn.execute("BEGIN")
    if conn.execute("PRAGMA application_id").fetchone()[0] != EVALUATION_ARCHIVE_APPLICATION_ID:
        raise ValueError("Missing Evaluation ledger archive marker.")
    if validate_schema(conn, EXPERIMENT_SCHEMA) != _SCHEMA_VERSION:
        raise ValueError("Unsupported Evaluation ledger snapshot schema.")
    objects = _objects(conn)
    del objects[_HISTORY]  # validate_schema checks the history table and its rows.
    if objects != _expected(EXPERIMENT_SCHEMA, _SCHEMA_VERSION):
        raise ValueError("Evaluation ledger snapshot includes unexpected SQLite schema objects.")
    if conn.execute(
        """SELECT 1 FROM sqlite_schema WHERE name GLOB 'sqlite_*' AND sql IS NOT NULL
           AND name<>'sqlite_sequence' LIMIT 1"""
    ).fetchone() or conn.execute("PRAGMA freelist_count").fetchone()[0]:
        raise ValueError("Evaluation ledger snapshot includes unexpected SQLite internal data.")
    if conn.execute("PRAGMA foreign_key_check").fetchone() or [
        row[0] for row in conn.execute("PRAGMA quick_check")
    ] != ["ok"]:
        raise ValueError("Evaluation ledger snapshot failed its SQLite integrity checks.")
    if shared:
        members = tuple(sorted(tuple(row) for row in conn.execute(
            "SELECT evaluation_version,id FROM evaluation_runs LIMIT 3")))
        if len(members) != 2 or (runs is not None and tuple(sorted(runs)) != members):
            raise ValueError("Shared ledger snapshot requires the two requested sealed Evaluation runs.")
        selection = _shared_selection(conn, members)
    else:
        run = conn.execute("SELECT id,evaluation_version FROM evaluation_runs LIMIT 2").fetchall()
        if len(run) != 1 or (run_id is not None and run[0]["id"] != run_id):
            raise ValueError("Evaluation ledger snapshot requires the one requested sealed Evaluation run.")
        selection = _selection(conn, run[0]["evaluation_version"], run[0]["id"])
    content = _Content(_Reader(conn), selection)
    content.trace(selection)
    _check_exact_rows(conn, selection, content)
    return selection


def build_snapshot(db, selection, destination_file):
    """Create and verify an archive SQLite file in the caller's private stage."""
    target = Path(destination_file)
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with closing(open_database(target, EXPERIMENT_SCHEMA)) as conn:
            with transaction(conn):
                conn.execute("PRAGMA defer_foreign_keys=ON")
                conn.execute(f"PRAGMA application_id={EVALUATION_ARCHIVE_APPLICATION_ID}")
                _Content(_Reader(db), selection).trace(selection, conn)
            if isinstance(selection, SharedLedgerSelection):
                return validate_snapshot(conn, shared=True, runs=selection.runs)
            return validate_snapshot(conn, run_id=selection.evaluation_run_id)
    except BaseException:
        target.unlink()
        raise
