"""Provider-private duplex receipts, separate from the authoritative Core ledger.

The guardian caps its actually admitted messages and replay attempts together.
Here outbound originals plus replay intents share one capped budget, while
acquired inbound frames have a separate budget with the same bounds. An intent
may never reach the guardian, so retaining it must not prevent acquisition of
already admitted output. Provider logical frames total at most twice each cap;
SQLite indexes, receipts and other storage overhead are not frame bytes.
"""

from contextlib import closing, contextmanager
import os
import sqlite3

from ._database_migrations import DatabaseSchema, Migration, open_database
from ._content_identity import request_digest
from .sdk.candidate_protocol import decode_json, encode_json, validate_program_transport


SQL = """
CREATE TABLE provider(singleton INTEGER PRIMARY KEY CHECK(singleton=1),identity TEXT NOT NULL,config BLOB NOT NULL);
CREATE TABLE messages(submission TEXT NOT NULL,direction TEXT NOT NULL,message_id TEXT NOT NULL,sequence INTEGER NOT NULL,
                      frame BLOB NOT NULL,receipt BLOB,PRIMARY KEY(submission,direction,message_id),UNIQUE(submission,direction,sequence));
"""
REPLAY_SQL = """
CREATE TABLE replays(submission TEXT NOT NULL,replay_id TEXT NOT NULL,message_id TEXT NOT NULL,
                     sequence INTEGER NOT NULL,frame BLOB NOT NULL,receipt BLOB,
                     PRIMARY KEY(submission,replay_id));
"""
ARTIFACT_SQL = """
CREATE TABLE generator_artifacts(submission TEXT NOT NULL,request_id TEXT NOT NULL,journal_id TEXT NOT NULL,
                                 receipt BLOB NOT NULL,PRIMARY KEY(submission,request_id),UNIQUE(submission,journal_id));
"""
USAGE_SQL = """
CREATE TABLE channel_usage(
    submission TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    frame_count INTEGER NOT NULL CHECK(frame_count>=0),
    frame_bytes INTEGER NOT NULL CHECK(frame_bytes>=0),
    PRIMARY KEY(submission,direction)
) WITHOUT ROWID;
INSERT INTO channel_usage
    SELECT submission,direction,SUM(frame_count),SUM(frame_bytes) FROM (
        SELECT submission,direction,COUNT(*) AS frame_count,SUM(length(frame)) AS frame_bytes
        FROM messages GROUP BY submission,direction
        UNION ALL
        SELECT submission,'outbound',COUNT(*),SUM(length(frame)) FROM replays GROUP BY submission
    ) GROUP BY submission,direction;
CREATE TRIGGER candidate_count_message AFTER INSERT ON messages
BEGIN
    INSERT INTO channel_usage VALUES(NEW.submission,NEW.direction,1,length(NEW.frame))
    ON CONFLICT(submission,direction) DO UPDATE SET
         frame_count=frame_count+1,frame_bytes=frame_bytes+excluded.frame_bytes;
END;
CREATE TRIGGER candidate_count_replay AFTER INSERT ON replays
BEGIN
    INSERT INTO channel_usage VALUES(NEW.submission,'outbound',1,length(NEW.frame))
    ON CONFLICT(submission,direction) DO UPDATE SET
         frame_count=frame_count+1,frame_bytes=frame_bytes+excluded.frame_bytes;
END;
"""
SCHEMA = DatabaseSchema("candidate-channel-provider",
                        (Migration(1, SQL), Migration(2, REPLAY_SQL), Migration(3, ARTIFACT_SQL), Migration(4, USAGE_SQL)),
                        frozenset({"provider", "messages", "replays", "generator_artifacts"}), 1)
# Original envelope <=1 MiB plus private attempt identity <=512 bytes.
_REPLAY_RECEIPT_MAX = 2 * 1024 * 1024


def candidate_replay_id(journal_id, message_id):
    """Private attempt identity; the public wire envelope remains unchanged."""
    if any(not isinstance(value, str) or not value for value in (journal_id, message_id)):
        raise ValueError("Replay identity requires the original journal and message IDs.")
    return request_digest(["candidate-resume-v1", journal_id, message_id])


def validate_replay_id(value):
    if type(value) is not str or not value or len(value.encode("utf-8")) > 512:
        raise ValueError("Private replay_id requires 1..512 UTF-8 bytes.")
    return value


class ChannelStore:
    def __init__(self, journal, caps):
        self.journal, self.caps = journal, caps
        self.path = journal.directory / "channel.sqlite3"
        self.binding = encode_json({"backend_id": journal.identity, "config": journal.config})
        if self.path.is_symlink():
            raise ValueError("Candidate channel requires an ordinary private journal.")
        with journal.database() as db:
            if (not self.path.exists() or not self.path.stat().st_size) and db.execute("SELECT 1 FROM jobs").fetchone():
                raise ValueError("Channel history is missing for existing native submissions.")
        # A different provider must not upgrade the original owner's journal.
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='provider'").fetchone():
                    old = db.execute("SELECT identity,config FROM provider").fetchone()
                    if old is not None and old != (journal.identity, self.binding):
                        raise ValueError("Candidate channel deployment differs.")
        with closing(open_database(self.path, SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM provider").fetchone()
            if old is None:
                if db.execute("SELECT 1 FROM messages").fetchone():
                    raise ValueError("Channel authority is missing from existing history.")
                db.execute("INSERT INTO provider VALUES(1,?,?)", (journal.identity, self.binding))
            elif old["identity"] != journal.identity or old["config"] != self.binding:
                raise ValueError("Candidate channel deployment differs.")
            db.commit()
        os.chmod(self.path, 0o600)

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute("SELECT * FROM provider").fetchone()
                if old is None or old["identity"] != self.journal.identity or old["config"] != self.binding:
                    raise ValueError("Candidate channel authority changed or was removed.")
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def _frame(self, direction, value, wire):
        value = validate_program_transport(value, direction=direction, wire=wire, max_bytes=self.caps["max_line_bytes"])
        frame = encode_json(value, max_bytes=self.caps["max_line_bytes"])
        if len(frame) + 1 > self.caps["max_line_bytes"]:
            raise ValueError("Candidate envelope and newline exceed the channel bound.")
        return value, frame

    def _save(self, db, submission, direction, value, frame, receipt=None, *, wire):
        old = db.execute("SELECT frame FROM messages WHERE submission=? AND direction=? AND message_id=?",
                         (submission, direction, value["message_id"])).fetchone()
        if old is not None:
            if old[0] != frame:
                raise ValueError("Candidate message identity has changed immutable content.")
        else:
            if wire == "generator" and direction == "outbound" and value["sequence"] != 1:
                reply_id = value["payload"]["id"]
                request = db.execute("""SELECT 1 FROM messages WHERE submission=? AND direction='inbound'
                    AND json_extract(CAST(frame AS TEXT),'$.payload.id')=? LIMIT 1""", (submission, reply_id)).fetchone()
                if request is None:
                    raise ValueError("Generator reply has no request on this execution.")
            count, size = self._capacity(db, submission, direction)
            if count >= self.caps["max_messages"] or size + len(frame) > self.caps["max_journal_bytes"]:
                raise ValueError("Candidate channel capacity exceeded.")
            if direction == "inbound":
                last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM messages WHERE submission=? AND direction='inbound'", (submission,)).fetchone()[0]
                if value["sequence"] != last + 1:
                    raise ValueError("Candidate output history has a sequence gap.")
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,NULL)", (submission, direction, value["message_id"], value["sequence"], frame))
        if receipt is not None:
            db.execute("UPDATE messages SET receipt=? WHERE submission=? AND direction=? AND message_id=?",
                       (encode_json(receipt), submission, direction, value["message_id"]))

    def save(self, submission, direction, value, receipt=None, *, wire="candidate"):
        value, frame = self._frame(direction, value, wire)
        with self.database() as db:
            self._save(db, submission, direction, value, frame, receipt, wire=wire)
        return value

    def sent_receipt(self, submission, value, *, replay_id=None, wire="candidate"):
        """Read a confirmed historical write, never another attempt's receipt.

        The provider holds its submission lock and has already saved the exact
        intent. This read still verifies the frame and receipt; cached sent is
        neither current process liveness nor Candidate consumption evidence.
        """
        value, frame = self._frame("outbound", value, wire)
        if replay_id is not None:
            replay_id = validate_replay_id(replay_id)
        with self.database() as db:
            if replay_id is None:
                row = db.execute("SELECT frame,receipt FROM messages WHERE submission=? AND direction='outbound' AND message_id=?",
                                 (submission, value["message_id"])).fetchone()
            else:
                row = db.execute("SELECT frame,receipt FROM replays WHERE submission=? AND replay_id=?",
                                 (submission, replay_id)).fetchone()
            if row is None:
                return None
            if row["frame"] != frame:
                raise ValueError("Saved delivery receipt identifies another original envelope.")
            if row["receipt"] is None:
                return None
            receipt = decode_json(row["receipt"], max_bytes=_REPLAY_RECEIPT_MAX)
            keys = {"message_id", "sequence", "phase"} | ({"replay_id"} if replay_id is not None else set())
            if (type(receipt) is not dict or set(receipt) != keys or receipt["message_id"] != value["message_id"]
                or type(receipt["sequence"]) is not int or receipt["sequence"] != value["sequence"]
                or receipt["phase"] not in ("queued", "sending", "sent")
                or (replay_id is not None and receipt["replay_id"] != replay_id)):
                raise ValueError("Malformed saved Candidate delivery receipt.")
            return receipt if receipt["phase"] == "sent" else None

    @staticmethod
    def _capacity(db, submission, direction):
        usage = db.execute("SELECT frame_count,frame_bytes FROM channel_usage WHERE submission=? AND direction=?",
                           (submission, direction)).fetchone()
        return (0, 0) if usage is None else usage

    def save_replay(self, submission, replay_id, value, receipt=None, *, wire="candidate"):
        replay_id = validate_replay_id(replay_id)
        value, frame = self._frame("outbound", value, wire)
        with self.database() as db:
            self._save(db, submission, "outbound", value, frame, wire=wire)
            old = db.execute("SELECT * FROM replays WHERE submission=? AND replay_id=?", (submission, replay_id)).fetchone()
            if old is not None:
                if old["frame"] != frame:
                    raise ValueError("Private replay attempt is bound to another original envelope.")
            else:
                count, size = self._capacity(db, submission, "outbound")
                if count >= self.caps["max_messages"] or size + len(frame) > self.caps["max_journal_bytes"]:
                    raise ValueError("Candidate replay capacity exceeded.")
                db.execute("INSERT INTO replays VALUES(?,?,?,?,?,NULL)",
                           (submission, replay_id, value["message_id"], value["sequence"], frame))
            if receipt is not None:
                if (type(receipt) is not dict or set(receipt) != {"replay_id", "message_id", "sequence", "phase"}
                    or receipt["replay_id"] != replay_id or receipt["message_id"] != value["message_id"]
                    or type(receipt["sequence"]) is not int or receipt["sequence"] != value["sequence"]
                    or receipt["phase"] not in ("queued", "sending", "sent")):
                    raise ValueError("Malformed private replay receipt.")
                if old is not None and old["receipt"] is not None:
                    previous = decode_json(old["receipt"], max_bytes=_REPLAY_RECEIPT_MAX)
                    if previous["phase"] == "sent" and receipt["phase"] != "sent":
                        raise ValueError("Confirmed replay delivery cannot regress.")
                db.execute("UPDATE replays SET receipt=? WHERE submission=? AND replay_id=?",
                           (encode_json(receipt, max_bytes=_REPLAY_RECEIPT_MAX), submission, replay_id))
        return value

    def generator_artifact(self, submission, request_id, journal_id, method, params, *, receipt=None):
        with self.database() as db:
            row = db.execute("""SELECT frame FROM messages WHERE submission=? AND direction='inbound'
                AND json_extract(CAST(frame AS TEXT),'$.payload.id')=? ORDER BY sequence LIMIT 1""",
                (submission, request_id)).fetchone()
            if row is None or decode_json(row["frame"], max_bytes=self.caps["max_line_bytes"])["payload"] != {
                "id": request_id, "method": method, "params": params,
            }:
                raise ValueError("Artifact has no matching acquired Generator request.")
            old = db.execute("SELECT * FROM generator_artifacts WHERE submission=? AND request_id=?",
                             (submission, request_id)).fetchone()
            if old is not None:
                if old["journal_id"] != journal_id or receipt is not None and old["receipt"] != encode_json(receipt):
                    raise ValueError("Generator artifact is bound to a different original receipt.")
                return decode_json(old["receipt"])
            if db.execute("SELECT 1 FROM generator_artifacts WHERE submission=? AND journal_id=?",
                          (submission, journal_id)).fetchone():
                raise ValueError("Service journal is bound to a different Generator artifact.")
            if receipt is not None:
                db.execute("INSERT INTO generator_artifacts VALUES(?,?,?,?)",
                           (submission, request_id, journal_id, encode_json(receipt)))
            return receipt

    def last_output(self, submission):
        with self.database() as db:
            return db.execute("SELECT COALESCE(MAX(sequence),0) FROM messages WHERE submission=? AND direction='inbound'", (submission,)).fetchone()[0]

    def outputs(self, submission, after, limit):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid Candidate output bounds.")
        with self.database() as db:
            rows = db.execute("SELECT frame FROM messages WHERE submission=? AND direction='inbound' AND sequence>? ORDER BY sequence LIMIT ?",
                              (submission, after, limit))
            result, size = [], 0
            for row in rows:
                if size + len(row[0]) > 2 * 1024 * 1024:
                    break
                result.append(decode_json(row[0], max_bytes=self.caps["max_line_bytes"]))
                size += len(row[0])
            return result
