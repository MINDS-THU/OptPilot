"""Transactional storage for frozen experiment definitions, inputs and results."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ._content_identity import BlobRef, canonical_json_bytes, request_digest
from ._active_schemas import EVALUATION_ARCHIVE_APPLICATION_ID, EXPERIMENT_SCHEMA
from ._database_migrations import open_database, validate_schema


DEFINITION_RECORD_FORMAT = "optpilot.definition-record.v1"
# Legacy query APIs must not deliver new kinds to clients using the old contract.
LEGACY_VERSION_FILTER = "json_extract(spec,'$.format') IS NOT 'optpilot.definition-record.v1'"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


_local = threading.local()


@contextmanager
def evaluation_connections(store):
    """Reuse validated connections on this thread for an exclusive local build.

    Callers must own the private workspace for the entire scope. Nested calls
    borrow different handles. Each read still gets its own consistent snapshot
    and each write has its own transaction. Never cache across workspaces.
    """
    if getattr(_local, "connections", None) is not None:
        raise RuntimeError("Cannot nest Evaluation connection scopes.")
    active = {"path": Path(store).resolve(), "read": [], "write": []}
    _local.connections = active
    try:
        yield
    finally:
        del _local.connections
        for db in active["read"] + active["write"]:
            db.close()


def _pool(path, kind):
    active = getattr(_local, "connections", None)
    if active is not None and active["path"] == path.resolve():
        return active[kind]
    return None


def _release(db, pool):
    if pool is None or len(pool) >= 4:
        db.close()
    else:
        db.rollback()
        db.row_factory = sqlite3.Row
        pool.append(db)


@contextmanager
def database(store):
    directory = Path(store)
    pool = _pool(directory, "write")
    if pool:
        db = pool.pop()
    else:
        directory.mkdir(parents=True, exist_ok=True)
        db = open_database(
            directory / "experiments.sqlite3", EXPERIMENT_SCHEMA, wal=True,
            read_only_application_id=EVALUATION_ARCHIVE_APPLICATION_ID,
        )
    try:
        yield db
    finally:
        _release(db, pool)


@contextmanager
def read_database(store):
    """Open an existing compatible ledger without creating or upgrading it."""
    path = Path(store).resolve() / "experiments.sqlite3"
    if not path.is_file():
        raise FileNotFoundError("The project has no saved experiment ledger.")
    pool = _pool(path.parent, "read")
    reuse = bool(pool)
    db = pool.pop() if reuse else sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        if not reuse:
            validate_schema(db, EXPERIMENT_SCHEMA)
    except BaseException:
        db.close()
        raise
    try:
        yield db
    finally:
        _release(db, pool)


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def encode(value):
    return canonical_json_bytes(value).decode("utf-8")


def definitions_only(root):
    """Both managed sessions and initialized project folders reject legacy writes."""
    return (os.environ.get("OPTPILOT_PROJECT_FORMAT") == "definition-v1"
            or (Path(root) / ".optpilot" / "definition-v1").is_file())


def persist_version(db, spec, content=None):
    is_definition = spec.get("format") == DEFINITION_RECORD_FORMAT
    if not is_definition:
        ledger = Path(db.execute("PRAGMA database_list").fetchone()[2])
        if definitions_only(ledger.parent.parent.parent):
            raise ValueError("This project only accepts definition-v1. Save an EnvironmentInterface before a Task.")
    for row in db.execute("SELECT spec FROM versions WHERE artifact=?", (spec["id"],)):
        if (json.loads(row["spec"]).get("format") == DEFINITION_RECORD_FORMAT) != is_definition:
            raise ValueError("Artifact ID is already used by another definition format.")
    for ref, data in (content or {}).items():
        db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (ref, data))
    version = "v-" + request_digest(spec)
    db.execute(
        """INSERT OR IGNORE INTO versions(id,artifact,revision,spec)
           SELECT ?,?,COALESCE(MAX(revision),0)+1,? FROM versions WHERE artifact=?""",
        (version, spec["id"], encode(spec), spec["id"]),
    )
    return version


def version_row(db, version):
    row = db.execute("SELECT * FROM versions WHERE id=?", (version,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown saved version {version!r}.")
    require_legacy_version(row)
    return row


def require_legacy_version(row):
    if json.loads(row["spec"]).get("format") == DEFINITION_RECORD_FORMAT:
        raise ValueError("This is a definition-v1 version. Use the definition API to read it.")


def version_spec(db, version):
    return json.loads(version_row(db, version)["spec"])


def version_info(row):
    require_legacy_version(row)
    spec = json.loads(row["spec"])
    version = {
        "id": row["id"], "artifactId": row["artifact"], "kind": spec["kind"],
        "name": spec["name"], "revision": row["revision"],
        "dependencies": spec["dependencies"],
        "fileCount": len(spec.get("fileRefs", {})),
    }

    for field in ("description", "format", "generatedByRunId", "generatorVersionId", "generationId"):
        if field in spec:
            version[field] = spec[field]
    if spec.get("resourceRequirements"):
        version["resourceRequirements"] = [
            {k: requirement[k] for k in ("capability", "unit", "resourceId") if k in requirement}
            for requirement in spec["resourceRequirements"]
        ]
    if spec["kind"] == "task":
        version.update(format=spec["decisionContract"]["format"], metrics=metric_names(spec),
                       metricDirections=metric_directions(spec))
        metadata = {}
        for metric in spec["metrics"]:
            if isinstance(metric, dict):
                display = {key: metric[key] for key in ("label", "unit", "description") if key in metric}
                if display:
                    metadata[metric["name"]] = display
        if metadata:
            version["metricDisplay"] = metadata
    if spec["kind"] == "environment" and spec.get("interface"):
        version["visual"] = True
        if spec["interface"].get("supportsEnvironmentPreview"):
            version["environmentPreview"] = True
    return version


def derivation_info(row):
    return {"baseVersionId": row["base"], "versionId": row["version"],
            "summary": row["summary"], "createdAt": row["created"]}


def metric_names(task):
    return [item if isinstance(item, str) else item["name"] for item in task["metrics"]]


def metric_directions(task):
    return {m if isinstance(m, str) else m["name"]:
            "maximize" if isinstance(m, str) else m.get("direction", "maximize")
            for m in task["metrics"]}


def get_review(db, review_id):
    row = db.execute("SELECT spec FROM reviews WHERE id=?", (review_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown reviewed study {review_id!r}.")
    return json.loads(row[0])


def get_run(db, run_id):
    row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown experiment run {run_id!r}.")
    return row


def get_trials(db, run_id):
    return [json.loads(row[0]) for row in db.execute(
        "SELECT spec FROM trials WHERE run=? ORDER BY rowid", (run_id,)
    )]


def put_trial(db, run_id, trial):
    db.execute(
        """INSERT INTO trials(id,run,candidate,instance,repetition,spec) VALUES (?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET spec=excluded.spec""",
        (trial["id"], run_id, trial["candidateVersionId"], trial["instanceVersionId"],
         trial["repetition"], encode(trial)),
    )


def put_trial_replay(db, trial_id, replay):
    format_id, payload = replay
    db.execute(
        "INSERT INTO trial_replays VALUES (?,?,?,?)",
        (trial_id, format_id, str(BlobRef.from_bytes(payload)), payload),
    )


def trial_replay(db, trial_id, format_id):
    row = db.execute(
        "SELECT digest, bytes FROM trial_replays WHERE trial=? AND format=?",
        (trial_id, format_id),
    ).fetchone()
    if row is None:
        return None
    if str(BlobRef.from_bytes(row["bytes"])) != row["digest"]:
        raise ValueError("The recorded trial trace failed its integrity check.")
    return row["bytes"]


def materialize(db, directory, specs):
    files = {}
    executable = set()
    for spec in specs:
        executable.update(spec.get("executableFiles", []))
        for path, ref in spec["fileRefs"].items():
            if path in files and files[path] != ref:
                raise ValueError(f"Frozen dependencies contain conflicting files at {path!r}.")
            files[path] = ref
    for path, ref in files.items():
        payload = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()[0]
        if str(BlobRef.from_bytes(payload)) != ref:
            raise ValueError(f"Frozen source failed its integrity check at {path!r}.")
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        if path in executable:
            target.chmod(0o755)

