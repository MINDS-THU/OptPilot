"""Private durable broker/outbox state, independent of Core service effects."""

from __future__ import annotations

from contextlib import contextmanager, closing
import hashlib
import os
from pathlib import Path
import sqlite3
import time
import uuid

try:
    import fcntl
except ImportError:
    fcntl = None

from ._database_migrations import DatabaseSchema, Migration, open_database
from ._procedure_contract import MAX_JSON, copy, text, reply_value, service_error
from .sdk.protocol import encode_json, decode_json, error_result


SQL = """
CREATE TABLE provider(singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL, binding TEXT NOT NULL);
CREATE TABLE runs(submission TEXT PRIMARY KEY, program_run_id TEXT NOT NULL UNIQUE, native_id TEXT NOT NULL UNIQUE,
    request TEXT NOT NULL, phase TEXT NOT NULL, data TEXT NOT NULL, accepted_at REAL NOT NULL,
    started_at REAL, ended_at REAL, stderr BLOB NOT NULL DEFAULT X'', stderr_bytes INTEGER NOT NULL DEFAULT 0,
    wire_bytes INTEGER NOT NULL DEFAULT 0, wire_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE requests(sequence INTEGER PRIMARY KEY, submission TEXT NOT NULL REFERENCES runs(submission),
    request_id TEXT NOT NULL, request TEXT NOT NULL, reply TEXT, terminal INTEGER NOT NULL DEFAULT 0,
    UNIQUE(submission,request_id));
CREATE TABLE outbox(sequence INTEGER PRIMARY KEY, submission TEXT NOT NULL REFERENCES runs(submission),
    request_id TEXT, frame TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE evidence(sequence INTEGER PRIMARY KEY, submission TEXT NOT NULL REFERENCES runs(submission),
    kind TEXT NOT NULL, value TEXT NOT NULL, observed_at REAL NOT NULL);
"""
OUTBOX_COUNTERS = """
ALTER TABLE runs ADD COLUMN reply_count INTEGER NOT NULL DEFAULT 0 CHECK(reply_count >= 0);
ALTER TABLE runs ADD COLUMN reply_bytes INTEGER NOT NULL DEFAULT 0 CHECK(reply_bytes >= 0);
CREATE INDEX procedure_outbox_delivery ON outbox(submission,request_id,state);
CREATE INDEX procedure_outbox_pending ON outbox(submission,sequence) WHERE state='pending';
CREATE INDEX procedure_outbox_unsent_reply ON outbox(submission,request_id) WHERE state!='sent';
CREATE INDEX procedure_requests_pending ON requests(submission,sequence) WHERE terminal=0;
UPDATE runs SET (reply_count,reply_bytes) = (
    SELECT COUNT(*),COALESCE(SUM(length(CAST(frame AS BLOB))),0)
    FROM outbox WHERE outbox.submission=runs.submission
);
CREATE TRIGGER procedure_count_outbox_frame AFTER INSERT ON outbox
BEGIN
    UPDATE runs SET reply_count=reply_count+1,reply_bytes=reply_bytes+length(CAST(NEW.frame AS BLOB))
    WHERE submission=NEW.submission;
END;
"""
SCHEMA = DatabaseSchema("trusted-procedure-host", (Migration(1, SQL), Migration(2, OUTBOX_COUNTERS)),
                        frozenset({"provider", "runs", "requests", "outbox", "evidence"}), 1)
# Independent per-run limits. The frame bound accommodates long interactions
# with small messages, while the byte bound still limits durable payload size.
MAX_STREAM_FRAMES = 100_000
MAX_STREAM_BYTES = 64 * 1024 * 1024


def encode(value):
    return encode_json(value, max_bytes=MAX_JSON).decode()


def decode(value):
    return decode_json(value.encode(), max_bytes=MAX_JSON)


class ProcedureConflict(ValueError):
    """A fixed program, request, return or runtime identity differs."""


class Store:
    def __init__(self, directory, binding=None):
        if fcntl is None:
            raise NotImplementedError("The trusted procedure broker requires POSIX flock.")
        self.directory = Path(directory).absolute()
        self.path = self.directory / "procedure.sqlite3"
        self.locks = self.directory / "locks"
        if binding is None:
            if not self.path.is_file():
                raise ValueError("The original provider journal is missing.")
            with closing(sqlite3.connect(self.path)) as db:
                self.identity, self.binding = db.execute("SELECT identity,binding FROM provider").fetchone()
            return
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.locks.mkdir(exist_ok=True, mode=0o700)
        if self.directory.is_symlink() or self.path.is_symlink() or self.locks.is_symlink():
            raise ValueError("Provider state requires ordinary private directories.")
        if any(self.locks.iterdir()) and (not self.path.exists() or self.path.stat().st_size == 0):
            raise ValueError("Prior provider history is missing; never recreate or relaunch it.")
        self.binding = encode(binding)
        # A current build cannot claim a provider with a different fixed
        # implementation. Leave its journal schema readable by the owner too.
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='provider'").fetchone():
                    existing = db.execute("SELECT binding FROM provider").fetchone()
                    if existing is not None and existing[0] != self.binding:
                        raise ProcedureConflict("Fixed procedure host/runtime binding differs.")
        with closing(open_database(self.path, SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM provider").fetchone()
            if row is None:
                if any(self.locks.iterdir()) or db.execute("SELECT 1 FROM runs").fetchone():
                    raise ValueError("Provider identity is missing from existing history.")
                self.identity = "trusted-procedure-" + uuid.uuid4().hex
                db.execute("INSERT INTO provider VALUES (1,?,?)", (self.identity, self.binding))
            else:
                if row["binding"] != self.binding:
                    raise ProcedureConflict("Fixed procedure host/runtime binding differs.")
                self.identity = row["identity"]
            db.commit()
        self.path.chmod(0o600)

    @contextmanager
    def database(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM provider").fetchone()
            if row is None or (row["identity"], row["binding"]) != (self.identity, self.binding):
                raise ProcedureConflict("Provider authority changed or disappeared.")
            yield db
            if write:
                db.commit()

    def coordinate(self, submission):
        text(submission, "submission_id")
        return hashlib.sha256(submission.encode()).hexdigest()

    def lock_file(self, submission, kind):
        return self.locks / (self.coordinate(submission) + "." + kind)

    @contextmanager
    def lock(self, submission, *, kind="controller", wait=True):
        descriptor = os.open(self.lock_file(submission, kind), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        acquired = False
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if not wait or time.monotonic() >= deadline:
                        raise TimeoutError("Original procedure coordination is still active.") from None
                    time.sleep(0.01)
            yield descriptor
        finally:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def alive(self, submission, identity):
        path = self.lock_file(submission, "broker")
        if identity is None or not path.exists() or path.is_symlink():
            return False
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if [info.st_dev, info.st_ino] != identity:
                return False
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
        finally:
            os.close(descriptor)

    def read(self, submission):
        with self.database() as db:
            row = db.execute("SELECT * FROM runs WHERE submission=?", (submission,)).fetchone()
        if row is None:
            raise ValueError("Unknown procedure submission.")
        result = dict(row)
        result["request"], result["data"] = decode(row["request"]), decode(row["data"])
        return result

    def evidence(self, db, submission, kind, value):
        db.execute("INSERT INTO evidence(submission,kind,value,observed_at) VALUES (?,?,?,?)",
                   (submission, kind, encode(value), time.time()))

    def admit(self, submission, request):
        conflict = False
        with self.database(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE submission=?", (submission,)).fetchone()
            if row is not None:
                if row["request"] != encode(request):
                    self.evidence(db, submission, "submission_conflict", request)
                    conflict = True
            else:
                other = db.execute("SELECT submission FROM runs WHERE program_run_id=?",
                                   (request["input"]["start"]["program_run_id"],)).fetchone()
                if other:
                    self.evidence(db, other[0], "program_identity_conflict", {"submission": submission, "request": request})
                    conflict = True
                else:
                    native = self.identity + ":" + self.coordinate(submission)
                    data = {"status": "accepted", "broker_lock": None, "broker_pid": None,
                            "child_pid": None, "stage": None, "protocol_error": None,
                            "exit_code": None, "cancel_requested": False, "cancelled": False}
                    db.execute("INSERT INTO runs(submission,program_run_id,native_id,request,phase,data,accepted_at) "
                               "VALUES (?,?,?,?,?,?,?)", (submission, request["input"]["start"]["program_run_id"],
                                native, encode(request), "admitted", encode(data), time.time()))
        if conflict:
            raise ProcedureConflict("Submission or program identity has different fixed content.")
        return self.read(submission)

    def update(self, submission, *, phase=None, data=None, **columns):
        if set(columns) - {"started_at", "ended_at", "stderr", "stderr_bytes"}:
            raise ValueError("Unknown operational state column.")
        with self.database(write=True) as db:
            row = db.execute("SELECT data FROM runs WHERE submission=?", (submission,)).fetchone()
            values = decode(row[0])
            values.update(data or {})
            columns["data"] = encode(values)
            if phase is not None:
                columns["phase"] = phase
            db.execute("UPDATE runs SET " + ",".join(key + "=?" for key in columns) + " WHERE submission=?",
                       (*columns.values(), submission))

    def _enqueue(self, db, submission, frame):
        encoded = encode(frame)
        identity = frame.get("id")
        if db.execute("SELECT 1 FROM outbox WHERE submission=? AND request_id IS ? AND state!='sent' AND frame=?",
                      (submission, identity, encoded)).fetchone() is not None:
            return
        usage = db.execute("SELECT reply_count,reply_bytes FROM runs WHERE submission=?", (submission,)).fetchone()
        if usage is None:
            raise ValueError("Unknown procedure submission.")
        if usage["reply_count"] >= MAX_STREAM_FRAMES or usage["reply_bytes"] + len(encoded.encode()) > MAX_STREAM_BYTES:
            raise ValueError("Procedure reply stream exceeded its fixed total bound.")
        db.execute("INSERT INTO outbox(submission,request_id,frame) VALUES (?,?,?)", (submission, identity, encoded))

    def ingest(self, submission, request, *, wire_bytes, maximum):
        with self.database(write=True) as db:
            run = db.execute("SELECT * FROM runs WHERE submission=?", (submission,)).fetchone()
            if run["wire_count"] >= MAX_STREAM_FRAMES or run["wire_bytes"] + wire_bytes > MAX_STREAM_BYTES:
                raise ValueError("Procedure request stream exceeded its fixed total bound.")
            db.execute("UPDATE runs SET wire_count=wire_count+1,wire_bytes=wire_bytes+? WHERE submission=?",
                       (wire_bytes, submission))
            row = db.execute("SELECT * FROM requests WHERE submission=? AND request_id=?",
                             (submission, request["id"])).fetchone()
            if row is not None:
                if row["request"] != encode(request):
                    self.evidence(db, submission, "request_identity_conflict", request)
                    self._enqueue(db, submission, {"id": request["id"], **error_result(
                        "rejected", "identity_conflict", "Request identity differs.")})
                elif row["reply"] is not None:
                    self._enqueue(db, submission, decode(row["reply"]))
                return
            db.execute("INSERT INTO requests(submission,request_id,request) VALUES (?,?,?)",
                       (submission, request["id"], encode(request)))
            error = service_error(request, decode(run["request"])["input"]["services"])
            if error:
                reply = {"id": request["id"], **error}
                encode_json(reply, max_bytes=maximum - 1)
                db.execute("UPDATE requests SET reply=?,terminal=1 WHERE submission=? AND request_id=?",
                           (encode(reply), submission, request["id"]))
                self._enqueue(db, submission, reply)

    def reply(self, submission, reply, maximum):
        conflict = False
        with self.database(write=True) as db:
            run = db.execute("SELECT request FROM runs WHERE submission=?", (submission,)).fetchone()
            if run is None:
                raise ValueError("Unknown procedure submission.")
            identity = reply.get("id") if type(reply) is dict else None
            row = db.execute("SELECT * FROM requests WHERE submission=? AND request_id=?", (submission, identity)).fetchone()
            if row is None:
                raise ValueError("Reply has no original durable request.")
            reply = reply_value(reply, decode(row["request"]), decode(run[0])["input"]["services"], maximum=maximum)
            encoded = encode(reply)
            if row["terminal"] and row["reply"] != encoded:
                self.evidence(db, submission, "terminal_reply_conflict", reply)
                conflict = True
            elif row["reply"] != encoded:
                db.execute("UPDATE requests SET reply=?,terminal=? WHERE submission=? AND request_id=?",
                           (encoded, reply["outcome"] != "unconfirmed", submission, identity))
                self._enqueue(db, submission, reply)
        if conflict:
            raise ProcedureConflict("Terminal ServiceReply is immutable.")
        return copy(reply)
