"""Transfer and query a private, isolated snapshot of one sealed Evaluation."""

from contextlib import contextmanager, closing
import hashlib
import hmac
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from ._evaluation_ledger_archive_source import ledger_snapshot, shared_ledger_snapshot
from ._evaluation_runtime_archive_source import _run
from .evaluation_queries import _evaluation_report


FORMAT = "optpilot.evaluation-ledger-archive.v1"
SHARED_FORMAT = "optpilot.shared-evaluation-ledger-archive.v1"
MAX_BYTES = 512 * 1024 * 1024
_BLOCK = 1024 * 1024


def _output(path):
    path = Path(path).expanduser().absolute()
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Output already exists: {path}")
    return path


def _open_file(path, flags):
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))


def _bytes(path, *, copy=None):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb", opener=_open_file) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Evaluation ledger archive requires a regular SQLite file.")
        if not 0 < info.st_size <= MAX_BYTES:
            raise ValueError("Evaluation ledger archive exceeds its SQLite file size limit or is empty.")
        while chunk := stream.read(_BLOCK):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("Evaluation ledger archive exceeds its SQLite file size limit.")
            digest.update(chunk)
            if copy is not None:
                copy.write(chunk)
        if size != info.st_size:
            raise ValueError("Evaluation ledger archive size changed while reading it.")
    return digest.hexdigest(), size


@contextmanager
def _read_snapshot(path, *, shared=False):
    from ._evaluation_ledger_archive_snapshot import validate_snapshot

    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            selection = validate_snapshot(db, shared=shared)
            if shared:
                yield db, {"runs": [_run(db, version, run_id) for version, run_id in selection.runs]}
            else:
                yield db, _run(db, selection.evaluation_version, selection.evaluation_run_id)
    except sqlite3.Error as error:
        raise ValueError("Invalid Evaluation ledger archive database.") from error


def _metadata(run, sha256, size, *, shared=False):
    return {"format": SHARED_FORMAT if shared else FORMAT, **run, "sha256": sha256, "size": size, "includes_private": True,
            "integrity_verified": True}


def preview(store, evaluation_version, run_id):
    """Show eligible relational scope without printing payloads or creating a file."""
    with ledger_snapshot(store, evaluation_version, run_id) as (db, selected):
        return {
            "format": FORMAT, **_run(db, evaluation_version, run_id), "requires_private_opt_in": True,
            "tables": {name: len(table.keys) for name, table in selected.tables.items()},
            "definition_roots": len(selected.version_roots), "blob_roots": len(selected.blob_roots),
            "sqlite_byte_limit": MAX_BYTES,
        }


def preview_shared(store, runs):
    """Preview an explicitly selected, closed pair of shared Callback runs."""
    with shared_ledger_snapshot(store, runs) as (db, selected):
        return {
            "format": SHARED_FORMAT, "runs": [_run(db, version, run_id) for version, run_id in selected.runs],
            "requires_private_opt_in": True,
            "tables": {name: len(table.keys) for name, table in selected.tables.items()},
            "definition_roots": len(selected.version_roots), "blob_roots": len(selected.blob_roots),
            "sqlite_byte_limit": MAX_BYTES,
        }


def export(store, evaluation_version, run_id, destination, *, include_private=False):
    """Publish a new private SQLite file and return the SHA-256 to retain."""
    from ._evaluation_ledger_archive_snapshot import build_snapshot

    if include_private is not True:
        raise ValueError("Review preview and pass --include-private to export the private ledger.")
    destination = _output(destination)
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-ledger-", dir=destination.parent) as temp:
        pending = Path(temp) / "ledger.sqlite3"
        with ledger_snapshot(store, evaluation_version, run_id) as (db, selected):
            build_snapshot(db, selected, pending)
        pending.chmod(0o600)
        checksum, size = _bytes(pending)
        with _read_snapshot(pending) as (_, run):
            if (run["evaluation_run_id"], run["evaluation_version"]) != (run_id, evaluation_version):
                raise ValueError("Exported Evaluation ledger has a different run identity.")
        os.link(pending, destination)
    return {**_metadata(run, checksum, size), "path": str(destination)}


def export_shared(store, runs, destination, *, include_private=False):
    """Publish the original closed shared-system facts in one private file."""
    from ._evaluation_ledger_archive_snapshot import build_snapshot

    if include_private is not True:
        raise ValueError("Review preview and pass --include-private to export the private ledger.")
    destination = _output(destination)
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-ledger-", dir=destination.parent) as temp:
        pending = Path(temp) / "ledger.sqlite3"
        with shared_ledger_snapshot(store, runs) as (db, selected):
            build_snapshot(db, selected, pending)
        pending.chmod(0o600)
        checksum, size = _bytes(pending)
        with _read_snapshot(pending, shared=True) as (_, original):
            if tuple((row["evaluation_version"], row["evaluation_run_id"]) for row in original["runs"]) != selected.runs:
                raise ValueError("Exported shared ledger has different run identities.")
        os.link(pending, destination)
    return {**_metadata(original, checksum, size, shared=True), "path": str(destination)}


@contextmanager
def _verified(path, sha256, *, parent=None, shared=False):
    if not isinstance(sha256, str) or re.fullmatch(r"[a-fA-F0-9]{64}", sha256) is None:
        raise ValueError("Supply the 64-character SHA-256 recorded at export.")
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-ledger-", dir=parent) as temp:
        pending = Path(temp).resolve() / "ledger.sqlite3"
        pending.touch(mode=0o600, exist_ok=False)
        with pending.open("wb") as stream:
            actual, size = _bytes(Path(path).expanduser(), copy=stream)
        if not hmac.compare_digest(actual, sha256.lower()):
            raise ValueError("Evaluation ledger archive failed its recorded SHA-256 check.")
        with _read_snapshot(pending, shared=shared) as (db, run):
            yield pending, db, _metadata(run, actual, size, shared=shared)


def inspect(path, *, sha256):
    """Verify immutable archive bytes and return the sealed run identity."""
    with _verified(path, sha256) as (_, _, metadata):
        return metadata


def inspect_shared(path, *, sha256):
    with _verified(path, sha256, shared=True) as (_, _, metadata):
        return metadata


def restore(path, destination, *, sha256):
    """Recover the verified snapshot to a new standalone file."""
    destination = _output(destination)
    with _verified(path, sha256, parent=destination.parent) as (pending, _, metadata):
        os.link(pending, destination)
    return {**metadata, "path": str(destination)}


def restore_shared(path, destination, *, sha256):
    destination = _output(destination)
    with _verified(path, sha256, parent=destination.parent, shared=True) as (pending, _, metadata):
        os.link(pending, destination)
    return {**metadata, "path": str(destination)}


@contextmanager
def open_read_only(path, *, sha256):
    """Yield a query-only SQLite connection and metadata to trusted local callers."""
    with _verified(path, sha256) as (_, db, metadata):
        yield db, metadata


@contextmanager
def open_shared_read_only(path, *, sha256):
    with _verified(path, sha256, shared=True) as (_, db, metadata):
        yield db, metadata


def report(path, *, sha256, revision):
    """Query one frozen report revision from verified archive bytes."""
    with open_read_only(path, sha256=sha256) as (db, metadata):
        return _evaluation_report(db, metadata["evaluation_version"], metadata["evaluation_run_id"], revision=revision)


def report_shared(path, *, sha256, run_id, revision):
    with open_shared_read_only(path, sha256=sha256) as (db, metadata):
        for run in metadata["runs"]:
            if run["evaluation_run_id"] == run_id:
                return _evaluation_report(db, run["evaluation_version"], run_id, revision=revision)
        raise ValueError("Unknown Evaluation run in the shared ledger archive.")
