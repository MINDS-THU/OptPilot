"""Provider-private request journal, independent of the Core evaluation ledger.

The POSIX request locks are crash-released and cover callbacks without holding
a database write transaction. Different IDs can progress concurrently, while
an identical ID attaches to its original dispatch. Neither lock release nor a
process restart proves an external action failed: dispatched requests require
the handler's explicit reconciliation path.

The provider controls this directory and its callers are trusted. These locks
are local coordination, not authentication, a same-user sandbox, or cross-host
distributed authority. Do not put this journal on a shared network filesystem.
"""

from __future__ import annotations

from contextlib import contextmanager, closing
import hashlib
import os
from pathlib import Path
import sqlite3
import time

try:
    import fcntl
except ImportError:  # The initial durable local provider is deliberately POSIX-only.
    fcntl = None

from .._database_migrations import DatabaseSchema, Migration, open_database
from .protocol import (
    DEFAULT_MAX_LINE_BYTES, ProtocolError, _bound, _text,
    decode_json, encode_json, validate_request, validate_result,
)


_SQL = """
CREATE TABLE sdk_provider (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    provider_id TEXT NOT NULL,
    binding_json TEXT NOT NULL
);
CREATE TABLE sdk_requests (
    request_id TEXT PRIMARY KEY,
    request_json TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('accepted','prepared','dispatched','terminal')),
    intent_json TEXT,
    unconfirmed_json TEXT,
    terminal_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK((phase='terminal') = (terminal_json IS NOT NULL))
);
CREATE TABLE sdk_conflicts (
    conflict_id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES sdk_requests(request_id),
    attempted_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""
_SCHEMA = DatabaseSchema("adapter-request-journal", (Migration(1, _SQL),),
                         frozenset({"sdk_provider", "sdk_requests", "sdk_conflicts"}), 1)


class JournalConflict(ValueError):
    """A known provider, request, contract, intent or terminal return differs."""


class RequestJournal:
    """Open one provider's durable request authority with a fixed deployment binding.

    binding is caller-supplied JSON naming the fixed implementation and resolved
    runtime. It must not include resolved credentials. Moving to another binding
    does not silently reuse this journal: an explicit migration/reconciliation
    protocol would be required. max_bytes bounds each stored JSON value.
    """

    def __init__(self, path, *, provider_id, binding, max_bytes=DEFAULT_MAX_LINE_BYTES, lock_timeout=30):
        if fcntl is None:
            raise NotImplementedError("The durable local SDK journal currently requires POSIX flock.")
        self.provider_id = _text(provider_id, "provider_id")
        self.max_bytes = _bound(max_bytes, "max_bytes", minimum=256)
        if type(binding) is not dict:
            raise ValueError("Provider binding must be a JSON object.")
        self._binding = self._encode(binding)
        if type(lock_timeout) not in (int, float) or not 0 < lock_timeout < float("inf"):
            raise ValueError("lock_timeout must be finite and positive.")
        self.lock_timeout = lock_timeout
        self.path = Path(path).expanduser().absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("A provider journal cannot be a symlink.")
        self._locks = self.path.parent / ("." + self.path.name + ".locks")
        self._locks.mkdir(mode=0o700, exist_ok=True)
        if self._locks.is_symlink() or not self._locks.is_dir():
            raise ValueError("Provider request locks require a private directory.")
        if any(self._locks.iterdir()) and (not self.path.exists() or self.path.stat().st_size == 0):
            raise ValueError("Provider request history is missing; do not recreate its authority or redispatch effects.")
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with closing(open_database(self.path, _SCHEMA, wal=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sdk_provider WHERE singleton=1").fetchone()
            if row is None:
                if (any(self._locks.iterdir()) or
                        db.execute("SELECT 1 FROM sdk_requests LIMIT 1").fetchone() is not None):
                    raise ValueError("Request journal has lost its provider binding.")
                db.execute("INSERT INTO sdk_provider VALUES (1,?,?)", (self.provider_id, self._binding))
            elif row["provider_id"] != self.provider_id or row["binding_json"] != self._binding:
                raise JournalConflict("Provider identity or fixed deployment binding differs.")
            db.commit()

    def _encode(self, value):
        return encode_json(value, max_bytes=self.max_bytes).decode("utf-8")

    def _decode(self, value):
        decoded = decode_json(value.encode("utf-8"), max_bytes=self.max_bytes)
        if self._encode(decoded) != value:
            raise ValueError("Journal JSON is not canonical.")
        return decoded

    @contextmanager
    def _database(self):
        with closing(sqlite3.connect(self.path, timeout=self.lock_timeout)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            # A handle cannot silently continue after its authority is replaced.
            row = db.execute("SELECT * FROM sdk_provider WHERE singleton=1").fetchone()
            if row is None or row["provider_id"] != self.provider_id or row["binding_json"] != self._binding:
                raise JournalConflict("Provider identity or fixed deployment binding differs.")
            yield db

    def _snapshot(self, row):
        request = validate_request(self._decode(row["request_json"]))
        if request["id"] != row["request_id"]:
            raise ValueError("Saved request identity differs from its journal key.")
        result = {"request": request, "contract": self._decode(row["contract_json"]),
                  "phase": row["phase"], "created_at": row["created_at"], "updated_at": row["updated_at"]}
        for name in ("intent", "unconfirmed", "terminal"):
            raw = row[name + "_json"]
            result[name] = None if raw is None else self._decode(raw)
            if name != "intent" and raw is not None:
                validate_result(result[name])
                if (result[name]["outcome"] == "unconfirmed") != (name == "unconfirmed"):
                    raise ValueError("Saved result is in the wrong journal column.")
        if row["phase"] in ("prepared", "dispatched") and result["contract"].get("mode") == "action":
            if row["intent_json"] is None:
                raise ValueError("Dispatched action is missing its native intent.")
        return result

    def read(self, request_id):
        """Inspect the original request and confirmed result without dispatching."""
        _text(request_id, "request_id")
        with self._database() as db:
            row = db.execute("SELECT * FROM sdk_requests WHERE request_id=?", (request_id,)).fetchone()
            return None if row is None else self._snapshot(row)

    @contextmanager
    def claim(self, request, contract):
        """Serialize one identity across processes; accepted intent commits before yield."""
        request = validate_request(request)
        original, contract_json = self._encode(request), self._encode(contract)
        if type(contract) is not dict or contract.get("mode") not in ("read", "action", "unsupported"):
            raise ValueError("Journal requests require an explicit handler contract.")
        identity = request["id"]
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self._locks / key, flags, 0o600)
        acquired = False
        entry = None
        try:
            deadline = time.monotonic() + self.lock_timeout
            while not acquired:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("The original provider request is still processing.") from None
                    time.sleep(0.01)
            conflict = False
            with self._database() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM sdk_requests WHERE request_id=?", (identity,)).fetchone()
                if row is None:
                    timestamp = time.time()
                    db.execute("""INSERT INTO sdk_requests
                        (request_id,request_json,contract_json,phase,created_at,updated_at)
                        VALUES (?,?,?,'accepted',?,?)""", (identity, original, contract_json, timestamp, timestamp))
                else:
                    self._snapshot(row)
                    if row["request_json"] != original or row["contract_json"] != contract_json:
                        self._conflict(db, identity, {"request": request, "contract": contract})
                        conflict = True
                db.commit()
            if conflict:
                raise JournalConflict("Request ID already has different content or handler contract.")
            entry = _Entry(self, identity)
            yield entry
        finally:
            if entry is not None:
                entry.active = False
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _conflict(self, db, identity, attempted):
        # A conflict can contain both a bounded request and bounded contract.
        # Keeping both must not turn a valid large-ID conflict into a codec error.
        encoded = encode_json(attempted, max_bytes=2 * self.max_bytes + 512).decode("utf-8")
        db.execute("INSERT INTO sdk_conflicts(request_id,attempted_json,created_at) VALUES (?,?,?)",
                   (identity, encoded, time.time()))


class _Entry:
    """Only usable while its journal claim owns the process lock."""

    def __init__(self, journal, identity):
        self.journal, self.identity, self.active = journal, identity, True

    def _check(self):
        if not self.active:
            raise RuntimeError("The request claim has already been released.")

    def snapshot(self):
        self._check()
        return self.journal.read(self.identity)

    @contextmanager
    def _write(self):
        self._check()
        with self.journal._database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sdk_requests WHERE request_id=?", (self.identity,)).fetchone()
            if row is None:
                raise ValueError("The claimed request disappeared.")
            self.journal._snapshot(row)
            yield db, row
            db.commit()

    def save_intent(self, intent):
        """Save pure preparation exactly once, before mark_dispatched or effects."""
        encoded = self.journal._encode(intent)
        conflict = False
        with self._write() as (db, row):
            if row["intent_json"] is not None:
                if row["intent_json"] != encoded:
                    self.journal._conflict(db, self.identity, {"intent": intent})
                    conflict = True
            elif row["phase"] != "accepted" or self.journal._decode(row["contract_json"])["mode"] != "action":
                raise ValueError("Only an accepted action can acquire native intent.")
            else:
                db.execute("UPDATE sdk_requests SET intent_json=?,phase='prepared',updated_at=? WHERE request_id=?",
                           (encoded, time.time(), self.identity))
        if conflict:
            raise JournalConflict("Native request intent is immutable.")

    def mark_dispatched(self):
        """Commit before executing; later claims must reconcile this state."""
        with self._write() as (db, row):
            if row["phase"] == "terminal":
                raise ValueError("A terminal request cannot dispatch again.")
            mode = self.journal._decode(row["contract_json"])["mode"]
            if mode == "unsupported" or (mode == "action" and row["intent_json"] is None):
                raise ValueError("Dispatch requires an explicitly prepared action or an effect-free read.")
            db.execute("UPDATE sdk_requests SET phase='dispatched',updated_at=? WHERE request_id=?",
                       (time.time(), self.identity))

    def save_result(self, result):
        """An unconfirmed result may evolve; all terminal MethodResults freeze."""
        encoded = self.journal._encode(validate_result(result))
        conflict = False
        with self._write() as (db, row):
            if row["terminal_json"] is not None:
                if row["terminal_json"] != encoded:
                    self.journal._conflict(db, self.identity, {"result": result})
                    conflict = True
            elif result["outcome"] == "unconfirmed":
                if row["phase"] != "dispatched":
                    raise ProtocolError("Only a dispatched request can remain unconfirmed.")
                db.execute("UPDATE sdk_requests SET unconfirmed_json=?,updated_at=? WHERE request_id=?",
                           (encoded, time.time(), self.identity))
            else:
                db.execute("UPDATE sdk_requests SET terminal_json=?,phase='terminal',updated_at=? WHERE request_id=?",
                           (encoded, time.time(), self.identity))
        if conflict:
            raise JournalConflict("The terminal method return is immutable.")
