"""Private callback simulation state, separate from the Core ledger."""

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


class CallbackConflict(ValueError):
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
_SQL += """
CREATE TABLE models(connection_id TEXT PRIMARY KEY REFERENCES sessions(connection_id), state TEXT NOT NULL, events TEXT NOT NULL);
CREATE TABLE native_requests(connection_id TEXT NOT NULL REFERENCES sessions(connection_id), request_id TEXT NOT NULL,
 operation TEXT NOT NULL,data TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('open','closed')),reason TEXT,
 PRIMARY KEY(connection_id,request_id));
CREATE TABLE advances(request_id TEXT PRIMARY KEY,connection_id TEXT NOT NULL REFERENCES sessions(connection_id),
 params TEXT NOT NULL,required_offset INTEGER NOT NULL,after_generation INTEGER NOT NULL,transition_at REAL NOT NULL,
 system_time REAL NOT NULL,result TEXT);
"""
# SQLite tracks the temporary broken references when replacing the parent table.
# Verify the completed replacement before resetting that deferred counter.
_SHARED_SESSIONS_SQL = """
PRAGMA defer_foreign_keys=ON;
CREATE TABLE callback_sessions(connection_id TEXT PRIMARY KEY,system_id TEXT NOT NULL,open_request TEXT NOT NULL UNIQUE,
 initial TEXT NOT NULL,session TEXT NOT NULL,sender_id TEXT NOT NULL,next_sequence INTEGER NOT NULL DEFAULT 1,
 next_offset INTEGER NOT NULL DEFAULT 1,disconnected INTEGER NOT NULL DEFAULT 0,terminating INTEGER NOT NULL DEFAULT 0,
 terminated INTEGER NOT NULL DEFAULT 0,disconnect_offset INTEGER);
INSERT INTO callback_sessions SELECT *,CASE WHEN disconnected=1 AND terminating=0 THEN next_offset-1 END FROM sessions;
DROP TABLE sessions;
ALTER TABLE callback_sessions RENAME TO sessions;
CREATE INDEX callback_sessions_system ON sessions(system_id);
CREATE TABLE connected_sessions(connection_id TEXT PRIMARY KEY REFERENCES sessions(connection_id),
 model_connection_id TEXT NOT NULL REFERENCES models(connection_id));
CREATE TABLE callback_migration_integrity(violations INTEGER CHECK(violations=0));
INSERT INTO callback_migration_integrity SELECT COUNT(*) FROM pragma_foreign_key_check;
DROP TABLE callback_migration_integrity;
PRAGMA defer_foreign_keys=OFF;
"""

_INDEPENDENT_STREAMS_SQL = """
CREATE TABLE native_callbacks(source_id TEXT PRIMARY KEY,model_connection_id TEXT NOT NULL REFERENCES models(connection_id),
 emission_key TEXT NOT NULL,body TEXT NOT NULL,system_time REAL,target_connection_id TEXT REFERENCES sessions(connection_id),
 UNIQUE(model_connection_id,emission_key));
CREATE TABLE callback_sources(message_id TEXT PRIMARY KEY REFERENCES outbox(message_id),
 source_id TEXT NOT NULL REFERENCES native_callbacks(source_id));
CREATE TABLE request_aliases(connection_id TEXT NOT NULL REFERENCES sessions(connection_id),request_id TEXT NOT NULL,
 model_connection_id TEXT NOT NULL,native_request_id TEXT NOT NULL,
 PRIMARY KEY(connection_id,request_id),UNIQUE(connection_id,model_connection_id,native_request_id),
 FOREIGN KEY(model_connection_id,native_request_id) REFERENCES native_requests(connection_id,request_id));
CREATE TABLE advance_prefixes(request_id TEXT NOT NULL REFERENCES advances(request_id),
 connection_id TEXT NOT NULL REFERENCES sessions(connection_id),required_offset INTEGER NOT NULL,
 PRIMARY KEY(request_id,connection_id));
INSERT INTO native_callbacks
 SELECT o.message_id,o.connection_id,o.emission_key,json_extract(o.envelope,'$.payload'),
        json_extract(o.envelope,'$.system_time'),
        CASE WHEN json_extract(o.envelope,'$.payload.call_id') IS NOT NULL THEN o.connection_id END
 FROM outbox o JOIN models m USING(connection_id)
 WHERE json_extract(o.envelope,'$.payload.type') IN ('operation_requested','request_closed','event');
INSERT INTO callback_sources SELECT source_id,source_id FROM native_callbacks;
INSERT INTO request_aliases SELECT connection_id,request_id,connection_id,request_id FROM native_requests;
INSERT INTO advance_prefixes SELECT request_id,connection_id,required_offset FROM advances;
"""

# Keep legacy full receipt values available for exact V1 retries. New rows use
# an empty value and two digests. The first V2 call can derive a legacy head
# from only that connection's latest original V1 receipt and retained outbox.
_RECEIPT_DIGESTS_SQL = """
ALTER TABLE receipts ADD COLUMN request_digest TEXT;
ALTER TABLE receipts ADD COLUMN prefix_digest TEXT;
CREATE INDEX callback_receipts_connection_generation ON receipts(connection_id,generation);
CREATE INDEX callback_receipts_connection_offset_generation ON receipts(connection_id,offset,generation);
CREATE UNIQUE INDEX callback_outbox_record_position ON outbox(connection_id,record_position)
 WHERE record_position IS NOT NULL;
"""

_SCHEMA = DatabaseSchema("callback-adapter-provider", (Migration(1, _SQL), Migration(2, _SHARED_SESSIONS_SQL),
    Migration(3, _INDEPENDENT_STREAMS_SQL), Migration(4, _RECEIPT_DIGESTS_SQL)),
    frozenset({"provider", "sessions", "controls", "control_changes", "calls", "cancellations", "outbox", "receipts", "evidence", "models", "native_requests", "advances"}), 1)


class Store:
    def __init__(self, directory, binding):
        if fcntl is None:
            raise NotImplementedError("The local callback Adapter requires POSIX file locks.")
        self.directory = Path(directory).expanduser().absolute()
        self.path = self.directory / "callback.sqlite3"
        request_path = self.directory / "requests.sqlite3"
        self.locks = self.directory / "call-locks"
        if request_path.exists() and not self.path.exists():
            raise ValueError("Callback provider or method history is missing; recovery cannot recreate it.")
        if self.locks.exists() and any(self.locks.iterdir()) and not self.path.exists():
            raise ValueError("Callback provider authority is missing.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.locks.mkdir(mode=0o700, exist_ok=True)
        if any(path.is_symlink() for path in (self.directory, self.path, request_path, self.locks)):
            raise ValueError("Callback provider state requires a private ordinary directory.")
        self.binding = encode(binding)
        with closing(open_database(self.path, _SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,binding,initialized FROM provider").fetchone()
            if row is None:
                self.identity = "callback-provider-" + uuid4().hex
                db.execute("INSERT INTO provider(singleton,id,binding) VALUES(1,?,?)", (self.identity, self.binding))
            else:
                if row["binding"] != self.binding:
                    raise CallbackConflict("Callback provider deployment or contracts differ.")
                if row["initialized"] and not request_path.exists():
                    raise ValueError("Callback method history is missing; recovery cannot recreate it.")
                self.identity = row["id"]
            if db.execute("SELECT 1 FROM sessions GROUP BY sender_id HAVING count(*)>1").fetchone():
                raise CallbackConflict("Legacy shared senders cannot be reassigned to independent connection streams.")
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
                raise CallbackConflict("Callback provider authority changed.")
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
