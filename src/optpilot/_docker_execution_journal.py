"""Provider-private physical execution authority, never a second Core ledger."""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import time
import uuid
import zlib

try:
    import fcntl
except ImportError:
    fcntl = None

from ._database_migrations import DatabaseSchema, Migration, open_database
from .sdk.protocol import decode_json, encode_json
from ._docker_execution_contract import MAX_JSON


SQL = """
CREATE TABLE provider(singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL,
                      config TEXT NOT NULL, endpoint TEXT);
CREATE TABLE jobs(submission TEXT PRIMARY KEY, request TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE evidence(sequence INTEGER PRIMARY KEY, submission TEXT NOT NULL REFERENCES jobs(submission),
                      kind TEXT NOT NULL, value TEXT NOT NULL, observed_at REAL NOT NULL);
"""
LOOKUP_SQL = """
CREATE INDEX docker_jobs_by_container ON jobs(json_extract(data,'$.container_id'))
    WHERE json_extract(data,'$.container_id') IS NOT NULL;
"""
SCHEMA = DatabaseSchema("docker-execution-provider", (Migration(1, SQL), Migration(2, LOOKUP_SQL)),
                        frozenset({"provider", "jobs", "evidence"}), 1)
_INSPECTION_ZLIB_V1 = b"Z"


def encode(value):
    return encode_json(value, max_bytes=MAX_JSON).decode("utf-8")


def decode(value):
    return decode_json(value.encode("utf-8"), max_bytes=MAX_JSON)


def evidence_json(kind, value):
    """Return the original JSON text of a legacy or compact evidence row."""
    if isinstance(value, str):
        if len(value) > MAX_JSON or len(value.encode("utf-8")) > MAX_JSON:
            raise ValueError("Docker evidence JSON exceeds the byte limit.")
        return value
    if kind != "inspection" or not isinstance(value, bytes) or not value.startswith(_INSPECTION_ZLIB_V1):
        raise ValueError("Unknown Docker evidence encoding.")
    if len(value) > MAX_JSON:
        raise ValueError("Docker evidence exceeds the stored byte limit.")
    stream = zlib.decompressobj()
    try:
        raw = stream.decompress(value[len(_INSPECTION_ZLIB_V1):], MAX_JSON + 1)
    except zlib.error as error:
        raise ValueError("Invalid compressed Docker inspection.") from error
    if len(raw) > MAX_JSON:
        raise ValueError("Expanded Docker inspection exceeds the byte limit.")
    if not stream.eof or stream.unused_data:
        raise ValueError("Compressed Docker inspection is incomplete or contains trailing bytes.")
    return raw.decode("utf-8")


def _compact_inspection(raw):
    value = _INSPECTION_ZLIB_V1 + zlib.compress(raw, level=1)
    return value if len(value) < len(raw) else raw.decode("utf-8")


class SubmissionConflict(ValueError):
    """A stable submission was reused with different native content."""


class Journal:
    def __init__(self, directory, config, *, compress_inspections=False):
        if fcntl is None:
            raise NotImplementedError("Docker execution journal currently requires POSIX flock.")
        self.directory = Path(directory).absolute()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "execution.sqlite3"
        self._compress_inspections = compress_inspections
        self.locks = self.directory / "locks"
        self.locks.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink() or self.path.is_symlink() or self.locks.is_symlink():
            raise ValueError("Provider authority requires a private ordinary directory.")
        if any(self.locks.iterdir()) and (not self.path.exists() or not self.path.stat().st_size):
            raise ValueError("Provider history is missing; original effects cannot be redispatched.")
        self.config = encode(config)
        # Leave an older deployment's journal usable by its frozen provider.
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='provider'").fetchone():
                    existing = db.execute("SELECT config FROM provider").fetchone()
                    if existing is not None and existing[0] != self.config:
                        raise SubmissionConflict("Fixed backend deployment configuration differs.")
        with closing(open_database(self.path, SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM provider").fetchone()
            if row is None:
                if any(self.locks.iterdir()) or db.execute("SELECT 1 FROM jobs").fetchone():
                    raise ValueError("Provider identity is missing from existing history.")
                self.identity = "docker-backend-" + uuid.uuid4().hex
                db.execute("INSERT INTO provider VALUES (1,?,?,NULL)", (self.identity, self.config))
            else:
                if row["config"] != self.config:
                    raise SubmissionConflict("Fixed backend deployment configuration differs.")
                self.identity = row["identity"]
            db.commit()
        os.chmod(self.path, 0o600)

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            row = db.execute("SELECT * FROM provider").fetchone()
            if row is None or row["identity"] != self.identity or row["config"] != self.config:
                raise SubmissionConflict("Provider authority changed or was removed.")
            yield db

    def endpoint(self, endpoint):
        endpoint = encode(endpoint)
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT endpoint FROM provider").fetchone()[0]
            if old is not None and old != endpoint:
                raise SubmissionConflict("The original Docker endpoint has changed.")
            db.execute("UPDATE provider SET endpoint=?", (endpoint,))
            db.commit()

    def endpoint_identity(self):
        """Read the pinned Docker endpoint without changing provider state."""
        with self.database() as db:
            value = db.execute("SELECT endpoint FROM provider").fetchone()[0]
            return None if value is None else decode(value)

    @contextmanager
    def lock(self, submission):
        if not isinstance(submission, str) or not submission or len(submission.encode()) > 512:
            raise ValueError("submission_id must contain 1..512 UTF-8 bytes.")
        key = hashlib.sha256(submission.encode()).hexdigest()
        descriptor = os.open(self.locks / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Original backend submission is still being reconciled.") from None
                    time.sleep(0.02)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def read(self, submission):
        with self.database() as db:
            row = db.execute("SELECT * FROM jobs WHERE submission=?", (submission,)).fetchone()
            return None if row is None else {"request": decode(row["request"]), **decode(row["data"])}

    def admit(self, submission, request, initial):
        conflict = False
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE submission=?", (submission,)).fetchone()
            if row is None:
                db.execute("INSERT INTO jobs VALUES (?,?,?)", (submission, encode(request), encode(initial)))
            elif row["request"] != encode(request):
                db.execute("INSERT INTO evidence(submission,kind,value,observed_at) VALUES (?,?,?,?)",
                           (submission, "conflict", encode(request), time.time()))
                conflict = True
            db.commit()
        if conflict:
            raise SubmissionConflict("Submission ID has different immutable native content.")
        return self.read(submission)

    def save(self, submission, data, *, evidence=None, kind="inspection"):
        data = {key: value for key, value in data.items() if key != "request"}
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE jobs SET data=? WHERE submission=?", (encode(data), submission)).rowcount != 1:
                raise ValueError("Unknown submission.")
            if evidence is not None:
                raw = encode_json(evidence, max_bytes=MAX_JSON)
                observed_at = time.time()
                if self._compress_inspections and kind == "inspection":
                    value = _compact_inspection(raw)
                else:
                    value = raw.decode("utf-8")
                db.execute("INSERT INTO evidence(submission,kind,value,observed_at) VALUES (?,?,?,?)",
                           (submission, kind, value, observed_at))
            db.commit()

    def find(self, container):
        with self.database() as db:
            matches = db.execute("SELECT submission FROM jobs WHERE json_extract(data,'$.container_id')=? LIMIT 2",
                                 (container,)).fetchall()
        if not matches:
            raise ValueError("Unknown backend execution identity.")
        if len(matches) != 1:
            raise SubmissionConflict("Native execution identity matches more than one submission.")
        return matches[0][0]
