"""Minimal program-side Candidate channel with durable message identities.

Copy this module and candidate_protocol.py into a granted SDK directory, or use
the installed optpilot.sdk package. One Channel owns stdin/stdout; diagnostics
belong on stderr. The journal records messages, not arbitrary application
effects. It cannot make a user callback exactly-once or restart a lost program.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
import threading
import uuid

try:
    from .candidate_protocol import (
        CandidateProtocolError, DEFAULT_MAX_LINE_BYTES, decode_candidate_envelope,
        decode_json, encode_candidate_envelope, encode_json, validate_candidate_envelope,
    )
except ImportError:  # The explicit, independently frozen two-file SDK bundle.
    from candidate_protocol import (
        CandidateProtocolError, DEFAULT_MAX_LINE_BYTES, decode_candidate_envelope,
        decode_json, encode_candidate_envelope, encode_json, validate_candidate_envelope,
    )


class Channel:
    """One real program connection; direction names in receipts are Core-relative.

    receive persists a valid input before exposing it to application code and
    skips exact replay. send freezes the chosen ID/payload/sequence before the
    first pipe write; retries and resend preserve the original envelope. The
    program's own recovery logic may inspect received(after_sequence=...) but
    must reconcile its application effects independently.
    """

    def __init__(self, journal_path, *, stdin=None, stdout=None, max_line_bytes=DEFAULT_MAX_LINE_BYTES,
                 max_messages=100000, max_journal_bytes=64 * 1024 * 1024):
        for name, value in (("max_line_bytes", max_line_bytes), ("max_messages", max_messages), ("max_journal_bytes", max_journal_bytes)):
            if type(value) is not int or value < 1:
                raise CandidateProtocolError(name + " must be a positive integer.")
        self.path = Path(journal_path).absolute()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise CandidateProtocolError("SDK journal must be an ordinary private file.")
        self.stdin = sys.stdin.buffer if stdin is None else stdin
        self.stdout = sys.stdout.buffer if stdout is None else stdout
        self.max_line_bytes, self.max_messages, self.max_journal_bytes = max_line_bytes, max_messages, max_journal_bytes
        self._reader, self._writer = threading.Lock(), threading.Lock()
        self._limits = encode_json({"max_line_bytes": max_line_bytes, "max_messages": max_messages,
                                    "max_journal_bytes": max_journal_bytes}).decode()
        with self._database() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS metadata(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                limits TEXT NOT NULL, program_start TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS messages(direction TEXT NOT NULL, message_id TEXT NOT NULL,
                sequence INTEGER NOT NULL, envelope BLOB NOT NULL, PRIMARY KEY(direction,message_id), UNIQUE(direction,sequence))""")
            row = db.execute("SELECT limits FROM metadata WHERE singleton=1").fetchone()
            if row is None:
                if db.execute("SELECT 1 FROM messages").fetchone():
                    raise CandidateProtocolError("SDK identity metadata is missing from existing history.")
                db.execute("INSERT INTO metadata VALUES(1,?,NULL)", (self._limits,))
            elif row[0] != self._limits:
                raise CandidateProtocolError("SDK channel limits differ from its original journal.")
        self.path.chmod(0o600)

    @contextmanager
    def _database(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _frame(self, value, direction):
        encoded = encode_candidate_envelope(value, direction=direction, max_bytes=self.max_line_bytes)
        if len(encoded) + 1 > self.max_line_bytes:
            raise CandidateProtocolError("Envelope and newline exceed the line bound.")
        return encoded

    def _insert(self, db, direction, envelope, frame):
        old = db.execute("SELECT envelope FROM messages WHERE direction=? AND message_id=?", (direction, envelope["message_id"])).fetchone()
        if old is not None:
            if old[0] != frame:
                raise CandidateProtocolError("Message identity has different immutable content.")
            return False
        sequence = db.execute("SELECT message_id FROM messages WHERE direction=? AND sequence=?", (direction, envelope["sequence"])).fetchone()
        if sequence is not None:
            raise CandidateProtocolError("Sequence is already bound to another message identity.")
        last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM messages WHERE direction=?", (direction,)).fetchone()[0]
        if direction == "inbound" and envelope["sequence"] <= last:
            raise CandidateProtocolError("A new program output cannot rewind its sequence.")
        count, size = db.execute("SELECT COUNT(*),COALESCE(SUM(length(envelope)),0) FROM messages").fetchone()
        if count >= self.max_messages or size + len(frame) > self.max_journal_bytes:
            raise CandidateProtocolError("Candidate SDK journal capacity reached.")
        db.execute("INSERT INTO messages VALUES(?,?,?,?)", (direction, envelope["message_id"], envelope["sequence"], frame))
        return True

    def receive(self):
        """Read the next new Core input, or None on clean channel EOF."""
        with self._reader:
            while True:
                line = self.stdin.readline(self.max_line_bytes + 1)
                if line == b"":
                    return None
                if type(line) is not bytes or len(line) > self.max_line_bytes or not line.endswith(b"\n"):
                    raise CandidateProtocolError("Candidate input is not a complete bounded JSON line.")
                value = decode_candidate_envelope(line[:-1], direction="outbound", max_bytes=self.max_line_bytes)
                frame = self._frame(value, "outbound")
                with self._database() as db:
                    start = db.execute("SELECT program_start FROM metadata WHERE singleton=1").fetchone()[0]
                    if start is None:
                        if value["sequence"] != 1 or value["payload"]["type"] != "program_started":
                            raise CandidateProtocolError("The first input must be sequence-one program_started.")
                        db.execute("UPDATE metadata SET program_start=? WHERE singleton=1", (frame.decode(),))
                    elif value["payload"]["type"] == "program_started" and start != frame.decode():
                        raise CandidateProtocolError("Program identity/start content is already fixed.")
                    new = self._insert(db, "outbound", value, frame)
                if new:
                    return value

    def _write(self, frame):
        pending = memoryview(frame + b"\n")
        while pending:
            count = self.stdout.write(pending)
            if type(count) is not int or count <= 0 or count > len(pending):
                raise OSError("Candidate output channel did not confirm its write.")
            pending = pending[count:]
        self.stdout.flush()

    def send(self, payload, *, message_id=None):
        """Persist before writing; an explicit existing message_id is a retry."""
        message_id = uuid.uuid4().hex if message_id is None else message_id
        checked = validate_candidate_envelope({"message_id": message_id, "sequence": 1, "payload": payload},
                                               direction="inbound", max_bytes=self.max_line_bytes)
        payload = checked["payload"]
        with self._writer:
            with self._database() as db:
                old = db.execute("SELECT envelope FROM messages WHERE direction='inbound' AND message_id=?", (message_id,)).fetchone()
                if old:
                    envelope = decode_json(old[0], max_bytes=self.max_line_bytes)
                    if encode_json(payload, max_bytes=self.max_line_bytes) != encode_json(envelope["payload"], max_bytes=self.max_line_bytes):
                        raise CandidateProtocolError("Message identity has different immutable payload.")
                    frame = old[0]
                else:
                    sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM messages WHERE direction='inbound'").fetchone()[0]
                    envelope = validate_candidate_envelope({"message_id": message_id, "sequence": sequence, "payload": payload},
                                                           direction="inbound", max_bytes=self.max_line_bytes)
                    frame = self._frame(envelope, "inbound")
                    self._insert(db, "inbound", envelope, frame)
            self._write(frame)
            return envelope

    def resend(self, message_id):
        with self._writer:
            with self._database() as db:
                old = db.execute("SELECT envelope FROM messages WHERE direction='inbound' AND message_id=?", (message_id,)).fetchone()
                if old is None:
                    raise CandidateProtocolError("Unknown original output message.")
            self._write(old[0])
            return decode_json(old[0], max_bytes=self.max_line_bytes)

    def received(self, *, after_sequence=0, limit=100):
        """Explicit application recovery view; it does not reapply callbacks."""
        if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise CandidateProtocolError("Invalid recovery cursor or limit.")
        with self._database() as db:
            rows = db.execute("SELECT envelope FROM messages WHERE direction='outbound' AND sequence>? ORDER BY sequence LIMIT ?",
                              (after_sequence, limit)).fetchall()
        return [decode_json(row[0], max_bytes=self.max_line_bytes) for row in rows]


__all__ = ["CandidateProtocolError", "Channel"]
