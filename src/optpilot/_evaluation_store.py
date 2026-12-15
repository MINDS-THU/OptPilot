"""Shared transaction helpers for the new Evaluation ledger.

These functions use their caller's connection and never start a nested
transaction, execute a program, or open a system connection.
"""

from __future__ import annotations

import json
import math
import time
from uuid import uuid4

from ._content_identity import BlobRef, canonical_json_bytes
from .definition_resources import _read_blob, store_file
from .definition_store import _read_record, _validate_links
from .definition_validation import _json_errors


class IdentityConflict(ValueError):
    """An existing identity is bound to different immutable content."""

    def __init__(self, message, *, issue_id=None):
        super().__init__(message)
        self.issue_id = issue_id


def text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a nonempty string.")
    return value


def finite_time(value=None):
    if value is None:
        return time.time()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Time must be a finite Unix timestamp.")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError("Time must be a finite Unix timestamp.") from error
    if not math.isfinite(result):
        raise ValueError("Time must be a finite Unix timestamp.")
    return result


def json_copy(value):
    errors = list(_json_errors(value))
    if errors:
        raise ValueError("; ".join(f"{error.path}: {error.message}" for error in errors[:8]))
    return json.loads(canonical_json_bytes(value))


def put_json(db, value):
    return store_file(db, canonical_json_bytes(json_copy(value)))["ref"]


def read_json(db, ref):
    BlobRef.parse(ref)
    data = _read_blob(db, ref)
    try:
        value = json.loads(data)
        if canonical_json_bytes(json_copy(value)) != data:
            raise ValueError("Stored JSON is not canonical.")
    except (TypeError, UnicodeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid JSON evidence at {ref!r}: {error}") from error
    return value


def get_run(db, run_id):
    text(run_id, "evaluation_run_id")
    row = db.execute("SELECT * FROM evaluation_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown Evaluation run {run_id!r}.")
    return row


def get_actor(db, run_id):
    text(run_id, "actor_run_id")
    row = db.execute("SELECT * FROM evaluation_actors WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown actor run {run_id!r}.")
    return row


def fixed_definition(db, ref, kind):
    """Resolve a typed fixed definition, including dependencies, in this snapshot."""
    _, record = _read_record(db, ref)
    kinds = (kind,) if isinstance(kind, str) else tuple(kind)
    if record["kind"] not in kinds:
        raise ValueError(f"Expected {' or '.join(kinds)}, found {record['kind']} at {ref!r}.")
    _validate_links(db, record["document"])
    return record["document"]


def record_issue(db, kind, evidence, *, evaluation_run_id=None, system_id=None, sender_id=None):
    """Append evidence; callers must commit before raising a reported conflict."""
    issue_id = "issue-" + uuid4().hex
    db.execute(
        """INSERT INTO evaluation_evidence_issues
           (issue_id,system_id,sender_id,evaluation_run_id,kind,evidence_blob,recorded_at)
           VALUES (?,?,?,?,?,?,?)""",
        (issue_id, system_id, sender_id, evaluation_run_id, text(kind, "issue kind"),
         put_json(db, evidence), finite_time()),
    )
    return issue_id
