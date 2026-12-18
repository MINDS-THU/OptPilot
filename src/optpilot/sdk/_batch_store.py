"""Private batch-provider state; the Core remains the record-position authority."""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

try:
    import fcntl
except ImportError:
    fcntl = None

from .._database_migrations import DatabaseSchema, Migration, open_database
from .protocol import decode_json, encode_json


MAX_BYTES = 8 * 1024 * 1024


def encode(value):
    return encode_json(value, max_bytes=MAX_BYTES).decode("utf-8")


def decode(value):
    return decode_json(value.encode("utf-8"), max_bytes=MAX_BYTES)


class BatchConflict(ValueError):
    """A provider identity is already bound to different content."""


_SQL = """
CREATE TABLE provider(singleton INTEGER PRIMARY KEY CHECK(singleton=1),id TEXT NOT NULL,binding TEXT NOT NULL,initialized INTEGER NOT NULL DEFAULT 0);
CREATE TABLE sessions(connection_id TEXT PRIMARY KEY,system_id TEXT NOT NULL UNIQUE,open_request TEXT NOT NULL UNIQUE,
 initial TEXT NOT NULL,session TEXT NOT NULL,sender_id TEXT NOT NULL UNIQUE,next_sequence INTEGER NOT NULL DEFAULT 1,
 next_offset INTEGER NOT NULL DEFAULT 1,disconnected INTEGER NOT NULL DEFAULT 0,terminating INTEGER NOT NULL DEFAULT 0,
 terminated INTEGER NOT NULL DEFAULT 0);
CREATE TABLE controls(assignment_id TEXT PRIMARY KEY,connection_id TEXT NOT NULL REFERENCES sessions(connection_id),
 revision INTEGER NOT NULL,active INTEGER NOT NULL,control TEXT NOT NULL,pending_request TEXT);
CREATE TABLE control_changes(request_id TEXT PRIMARY KEY,assignment_id TEXT NOT NULL REFERENCES controls(assignment_id),
 params TEXT NOT NULL,revision INTEGER NOT NULL,active INTEGER NOT NULL,required_offset INTEGER NOT NULL,
 after_generation INTEGER NOT NULL,transition_at REAL NOT NULL,result TEXT);
CREATE TABLE calls(call_id TEXT PRIMARY KEY,connection_id TEXT NOT NULL REFERENCES sessions(connection_id),
 original TEXT NOT NULL,intent TEXT,state TEXT NOT NULL);
CREATE TABLE cancellations(cancel_id TEXT PRIMARY KEY,call_id TEXT NOT NULL REFERENCES calls(call_id),result TEXT);
CREATE TABLE outbox(connection_id TEXT NOT NULL REFERENCES sessions(connection_id),offset INTEGER NOT NULL,
 message_id TEXT NOT NULL UNIQUE,sender_id TEXT NOT NULL,sequence INTEGER NOT NULL,envelope TEXT NOT NULL,
 emission_key TEXT NOT NULL,record_position INTEGER,PRIMARY KEY(connection_id,offset),
 UNIQUE(sender_id,sequence),UNIQUE(connection_id,emission_key));
CREATE TABLE receipts(generation INTEGER PRIMARY KEY AUTOINCREMENT,receipt_id TEXT NOT NULL UNIQUE,
 connection_id TEXT NOT NULL REFERENCES sessions(connection_id),offset INTEGER NOT NULL,boundary TEXT NOT NULL,value TEXT NOT NULL);
CREATE TABLE evidence(sequence INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,value TEXT NOT NULL,observed_at REAL NOT NULL);
"""
_SCHEMA = DatabaseSchema("batch-adapter-provider", (Migration(1, _SQL),),
    frozenset({"provider", "sessions", "controls", "control_changes", "calls", "cancellations", "outbox", "receipts", "evidence"}), 1)


class Store:
    def __init__(self, directory, binding):
        if fcntl is None:
            raise NotImplementedError("The local batch Adapter requires POSIX file locks.")
        self.directory = Path(directory).expanduser().absolute()
        self.path = self.directory / "batch.sqlite3"
        request_path = self.directory / "requests.sqlite3"
        self.locks = self.directory / "call-locks"
        if request_path.exists() and not self.path.exists():
            raise ValueError("Batch provider or method history is missing; recovery cannot recreate it.")
        if self.locks.exists() and any(self.locks.iterdir()) and not self.path.exists():
            raise ValueError("Batch provider authority is missing.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.locks.mkdir(mode=0o700, exist_ok=True)
        if any(path.is_symlink() for path in (self.directory, self.path, request_path, self.locks)):
            raise ValueError("Batch provider state requires a private ordinary directory.")
        self.binding = encode(binding)
        with closing(open_database(self.path, _SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,binding,initialized FROM provider").fetchone()
            if row is None:
                self.identity = "batch-provider-" + uuid4().hex
                db.execute("INSERT INTO provider(singleton,id,binding) VALUES(1,?,?)", (self.identity, self.binding))
            else:
                if row["binding"] != self.binding:
                    raise BatchConflict("Batch provider deployment or contracts differ.")
                if row["initialized"] and not request_path.exists():
                    raise ValueError("Batch method history is missing; recovery cannot recreate it.")
                self.identity = row["id"]
            db.commit()
        os.chmod(self.path, 0o600)

    def initialized(self):
        with self.database(write=True) as db:
            db.execute("UPDATE provider SET initialized=1 WHERE singleton=1")

    @contextmanager
    def database(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            row = db.execute("SELECT id,binding FROM provider").fetchone()
            if row is None or row["id"] != self.identity or row["binding"] != self.binding:
                raise BatchConflict("Batch provider authority changed.")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    @contextmanager
    def call_lock(self, identity):
        name = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        descriptor = os.open(self.locks / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("Original call reconciliation remains in progress.") from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(descriptor)


def evidence(db, kind, value):
    db.execute("INSERT INTO evidence(kind,value,observed_at) VALUES(?,?,?)", (kind, encode(value), time.time()))
