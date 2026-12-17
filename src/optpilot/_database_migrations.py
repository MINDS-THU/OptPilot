"""Transactional schema upgrades for OptPilot's active SQLite stores.

An opener never changes a newer database. Compatible unversioned v0.2 stores
are adopted only after structural validation and a consistent private backup.
All pending migrations, their checksums and user_version commit together.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterator


class DatabaseSchemaError(RuntimeError):
    """A database cannot safely be opened by this Core build."""


@dataclass(frozen=True)
class Migration:
    version: int
    sql: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DatabaseSchema:
    name: str
    migrations: tuple[Migration, ...]
    required_legacy_tables: frozenset[str]
    legacy_version: int

    def __post_init__(self) -> None:
        if tuple(m.version for m in self.migrations) != tuple(range(1, len(self.migrations) + 1)):
            raise ValueError("Database migrations must be a complete ordered sequence starting at 1.")
        if not 1 <= self.legacy_version <= len(self.migrations):
            raise ValueError("The legacy layout must identify an existing migration version.")

    @property
    def version(self) -> int:
        return len(self.migrations)


_HISTORY = "_optpilot_migrations"
_HISTORY_SQL = """CREATE TABLE _optpilot_migrations (
    version INTEGER PRIMARY KEY, store TEXT NOT NULL,
    digest TEXT NOT NULL, applied_at TEXT NOT NULL
)"""
_SQL_TOKEN = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\]|\w+|[^\s]")


def _statements(script: str) -> Iterator[str]:
    """Keep trigger bodies intact without executescript's implicit commit."""
    buffer = ""
    for char in script:
        buffer += char
        if char == ";" and sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""
    if buffer.strip():
        raise DatabaseSchemaError("A database migration contains an incomplete SQL statement.")


def _normalized_sql(sql: str) -> tuple[str, ...]:
    # Preserve string literals (including defaults and trigger messages), while
    # accepting differences in whitespace and unquoted SQL keyword case.
    tokens = [token if token[0] in "'\"`[" else token.lower() for token in _SQL_TOKEN.findall(sql)]
    for position in range(len(tokens) - 2):
        if tokens[position : position + 3] == ["if", "not", "exists"]:
            del tokens[position : position + 3]
            break
    return tuple(tokens[:-1] if tokens and tokens[-1] == ";" else tokens)


_cached_sql_tokens = lru_cache(maxsize=512)(_normalized_sql)


def _objects(db: sqlite3.Connection) -> dict[str, tuple[str, tuple[str, ...]]]:
    # Read the current DDL on every open. Only reuse tokenization of the
    # same SQL text. Large extension definitions bypass the process cache.
    return {
        name: (kind, _cached_sql_tokens(sql) if len(sql) <= 8192 else _normalized_sql(sql))
        for name, kind, sql in db.execute(
            "SELECT name, type, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
        )
    }


@lru_cache(maxsize=32)
def _expected(schema: DatabaseSchema, version: int) -> dict[str, tuple[str, tuple[str, ...]]]:
    with closing(sqlite3.connect(":memory:")) as reference:
        for migration in schema.migrations[:version]:
            for statement in _statements(migration.sql):
                reference.execute(statement)
        return _objects(reference)


def validate_schema(db: sqlite3.Connection, schema: DatabaseSchema) -> int:
    """Read-only compatibility check, also usable by doctor on a mode=ro DB.

    Returns 0 for a supported legacy layout or an empty database. Unknown
    extension tables/indexes are retained; owned schema objects must match.
    This is a schema check, not a substitute for SQLite quick_check.
    """
    if db.in_transaction:
        return _validate_schema_snapshot(db, schema)
    # Keep version, metadata and DDL in one read snapshot when another opener
    # might be migrating. BEGIN is also valid on a mode=ro doctor connection.
    db.execute("BEGIN")
    try:
        return _validate_schema_snapshot(db, schema)
    finally:
        db.rollback()


def _validate_schema_snapshot(db: sqlite3.Connection, schema: DatabaseSchema) -> int:
    version = int(db.execute("PRAGMA user_version").fetchone()[0])
    if version > schema.version:
        raise DatabaseSchemaError(
            f"The {schema.name} database schema {version} is newer than supported version "
            f"{schema.version}. Upgrade OptPilot before opening it."
        )
    if version < 0:
        raise DatabaseSchemaError(f"The {schema.name} database has an invalid schema version {version}.")
    objects = _objects(db)
    if version == 0:
        if _HISTORY in objects:
            raise DatabaseSchemaError(f"The {schema.name} database has inconsistent migration metadata.")
        if not objects:
            return 0
        expected = _expected(schema, schema.legacy_version)
        required = schema.required_legacy_tables
    else:
        if objects.get(_HISTORY) != ("table", _cached_sql_tokens(_HISTORY_SQL)):
            raise DatabaseSchemaError(f"The {schema.name} database is missing valid migration metadata.")
        rows = [
            tuple(row)
            for row in db.execute(f"SELECT version, store, digest FROM {_HISTORY} ORDER BY version")
        ]
        wanted = [(m.version, schema.name, m.digest) for m in schema.migrations[:version]]
        if rows != wanted:
            raise DatabaseSchemaError(
                f"The {schema.name} database migration history differs from this build."
            )
        expected = _expected(schema, version)
        required = expected.keys()
    missing = set(required) - objects.keys()
    if missing:
        raise DatabaseSchemaError(
            f"Unsupported {schema.name} database layout; missing owned objects: {', '.join(sorted(missing))}."
        )
    for name in expected.keys() & objects.keys():
        if objects[name] != expected[name]:
            raise DatabaseSchemaError(
                f"Unsupported {schema.name} database layout for {name!r}. "
                "The database was not changed; restore a compatible backup or use its originating Core version."
            )
    return version


def _backup(path: Path, version: int) -> Path:
    """Snapshot committed WAL content while the upgrader holds the writer lock.

    A separate read-only connection is essential: backing up the connection
    that owns BEGIN IMMEDIATE can deadlock. The writer reservation ensures the
    backup and the following upgrade start from the same committed state.
    """
    descriptor, filename = tempfile.mkstemp(
        prefix=f"{path.name}.backup-v{version}-", suffix=".pending", dir=path.parent
    )
    temporary = Path(filename)
    os.close(descriptor)
    completed = temporary.with_suffix(".sqlite3")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as source:
            with closing(sqlite3.connect(temporary)) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise DatabaseSchemaError("The pre-upgrade database backup failed its integrity check.")
        # Windows fsync uses _commit, which requires a writable descriptor.
        # Reopen without truncating the verified SQLite backup.
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, completed)
        if os.name == "posix":
            parent = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        return completed
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _migrate(db: sqlite3.Connection, path: Path, schema: DatabaseSchema) -> None:
    version = validate_schema(db, schema)
    if version == schema.version:
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have completed the upgrade while we waited.
        version = validate_schema(db, schema)
        if version < schema.version:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise DatabaseSchemaError(f"The {schema.name} database failed its integrity check.")
            expected = _expected(schema, version or schema.legacy_version)
            for name, (kind, _) in _objects(db).items():
                if name in expected and kind == "table":
                    quoted = name.replace('"', '""')
                    if db.execute(f'PRAGMA foreign_key_check("{quoted}")').fetchone() is not None:
                        raise DatabaseSchemaError(
                            f"The {schema.name} database has invalid references in {name!r}."
                        )
            if _objects(db):
                _backup(path, version)
            if version == 0:
                db.execute(_HISTORY_SQL)
            for migration in schema.migrations[version:]:
                for statement in _statements(migration.sql):
                    db.execute(statement)
                db.execute(
                    f"INSERT INTO {_HISTORY} VALUES (?, ?, ?, ?)",
                    (
                        migration.version,
                        schema.name,
                        migration.digest,
                        datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    ),
                )
                db.execute(f"PRAGMA user_version={migration.version}")
            validate_schema(db, schema)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def open_database(
    path: Path,
    schema: DatabaseSchema,
    *,
    wal: bool = False,
    timeout: float = 30,
    read_only_application_id: int | None = None,
) -> sqlite3.Connection:
    """Open, validate and atomically upgrade a database; the caller owns close."""
    db = sqlite3.connect(path, timeout=timeout)
    db.row_factory = sqlite3.Row
    try:
        if (
            read_only_application_id is not None
            and db.execute("PRAGMA application_id").fetchone()[0] == read_only_application_id
        ):
            raise DatabaseSchemaError(
                "This is an isolated Evaluation archive. Use the read-only ledger archive API."
            )
        db.execute("PRAGMA foreign_keys=ON")
        _migrate(db, path, schema)
        # Journal mode changes happen only after compatibility and backup checks.
        if wal and db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            deadline = time.monotonic() + timeout
            while True:
                try:
                    db.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as error:
                    if "locked" not in str(error).lower() or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
        return db
    except BaseException:
        db.close()
        raise
