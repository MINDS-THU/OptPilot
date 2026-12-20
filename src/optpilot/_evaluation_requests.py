"""Durable executor-side request identities and method-result reconciliation.

This module records intent before dispatch; it never dispatches a method. Caller
authentication, method-specific parameter/return types and permissions belong
to the SDK dispatcher. A method's terminal result is independent of the ongoing
business state described by its value.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_store import (
    IdentityConflict,
    finite_time,
    fixed_definition,
    get_actor,
    get_run,
    json_copy,
    put_json,
    read_json,
    record_issue,
    text,
)
from ._experiment_store import database, encode, transaction


_CHANNELS = ("service", "adapter", "candidate_service")
_OUTCOMES = ("ok", "unsupported", "rejected", "failed", "unconfirmed")
_BINDINGS = (
    "evaluation_run_id", "actor_run_id", "environment_version", "connection_id",
    "parent_journal_id", "step_key",
)
_CONTENT_FIELDS = ("channel", "scope_id", "request_id", "method", *_BINDINGS)
_OWNED_PROGRESS = (
    "record_ingestion", "callback_sources", "tool_execution", "score_admission", "execution_preparations", "control_change",
    "call_submission", "call_reconciliation", "generator_trial_service", "generator_execution",
    "adapter_transport", "candidate_close", "procedure_service", "candidate_service", "system_request_assignment", "call_record_observations", "system_advance",
)


def validate_method_result(result):
    """Validate the closed MethodResult envelope, retaining unknown error codes.

    The method-specific value type T is checked by its dispatcher, not inferred
    from business fields such as ``status`` in an arbitrary JSON value.
    """
    result = json_copy(result)
    if not isinstance(result, dict) or set(result) - {"outcome", "value", "error"}:
        raise ValueError("MethodResult must contain only outcome, value and error.")
    if result.get("outcome") not in _OUTCOMES:
        raise ValueError("MethodResult has an invalid outcome.")
    if result["outcome"] == "ok":
        if "value" not in result or "error" in result:
            raise ValueError("An ok MethodResult requires value and forbids error.")
    else:
        error = result.get("error")
        if not isinstance(error, dict) or set(error) != {"code", "message", "details"}:
            raise ValueError("A non-ok MethodResult requires code, message and details in error.")
        text(error["code"], "MethodError.code")
        if not isinstance(error["message"], str):
            raise ValueError("MethodError.message must be a string.")
    return result


def _decode_column(value, label):
    try:
        decoded = json_copy(json.loads(value))
        if encode(decoded) != value:
            raise ValueError("JSON is not canonical.")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid saved request {label}: {error}") from error
    return decoded


def _content(record):
    return {**{key: record[key] for key in _CONTENT_FIELDS}, "params": record["params"]}


def _read_request(db, journal_id):
    """Read and verify a journal using the caller's transaction/snapshot."""
    text(journal_id, "journal_id")
    row = db.execute("SELECT * FROM evaluation_requests WHERE journal_id=?", (journal_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown request journal {journal_id!r}.")
    record = dict(row)
    record["params"] = read_json(db, record["params_blob"])
    if request_digest(_content(record)) != record["content_digest"]:
        raise ValueError(f"Request content integrity failure at {journal_id!r}.")
    for name in ("progress", "unconfirmed", "terminal"):
        raw = record.pop(name + "_json")
        value = None if raw is None else _decode_column(raw, name)
        if name == "progress":
            if not isinstance(value, dict):
                raise ValueError("Saved request progress must be an object.")
        elif value is not None:
            validate_method_result(value)
            if (name == "unconfirmed") != (value["outcome"] == "unconfirmed"):
                raise ValueError(f"Saved request {name} has an inconsistent outcome.")
        record[name] = value
    return record


def lookup_request(store, journal_id):
    """Return saved intent, progress and method results without producing effects."""
    with database(store) as db:
        db.execute("BEGIN")
        return _read_request(db, journal_id)


def _conflict(db, original, attempted, reason):
    issue_id = record_issue(
        db, "identity_conflict",
        {"journal_id": original["journal_id"], "reason": reason,
         "original": original, "attempted": attempted},
        evaluation_run_id=original["evaluation_run_id"],
    )
    return IdentityConflict(reason, issue_id=issue_id)


def _bind_request(db, content):
    """Resolve owning identities; no lifecycle or method authorization policy."""
    content = dict(content)
    owner = content["evaluation_run_id"]
    environment = content["environment_version"]

    def bind_owner(value):
        nonlocal owner
        if owner is not None and owner != value:
            raise ValueError("Request associations belong to different Evaluation runs.")
        owner = value

    def bind_environment(value):
        nonlocal environment
        if value is not None:
            if environment is not None and environment != value:
                raise ValueError("Request associations bind different Environments.")
            environment = value

    actor_id = content["actor_run_id"]
    if actor_id is not None:
        actor = get_actor(db, actor_id)
        bind_owner(actor["evaluation_run_id"])
        if content["channel"] != "adapter":
            roles = ("procedure", "generator") if content["channel"] == "service" else ("candidate", "background")
            if actor["managed"] or actor["role"] not in roles:
                raise ValueError("This request channel requires an unmanaged actor with the matching role.")

    if content["connection_id"] is not None:
        connection = db.execute(
            "SELECT * FROM evaluation_connections WHERE connection_id=?", (content["connection_id"],),
        ).fetchone()
        if connection is None:
            raise ValueError(f"Unknown connection {content['connection_id']!r}.")
        bind_owner(connection["evaluation_run_id"])
        bind_environment(connection["environment_version"])

    if content["parent_journal_id"] is not None:
        parent = _read_request(db, content["parent_journal_id"])
        if parent["evaluation_run_id"] is not None:
            bind_owner(parent["evaluation_run_id"])
        bind_environment(parent["environment_version"])
        if parent["connection_id"] is not None:
            if content["connection_id"] is not None and content["connection_id"] != parent["connection_id"]:
                raise ValueError("Request associations bind different connections.")
            content["connection_id"] = parent["connection_id"]

    if environment is not None:
        fixed_definition(db, environment, "Environment")
    if owner is not None:
        run = get_run(db, owner)
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        if environment is not None and environment not in evaluation["environments"].values():
            raise ValueError("Request Environment is not bound in its Evaluation.")
    content["evaluation_run_id"] = owner
    content["environment_version"] = environment
    return content


def _accept_request(
    db, *, channel, scope_id, request_id, method, params,
    evaluation_run_id=None, actor_run_id=None, environment_version=None,
    connection_id=None, parent_journal_id=None, step_key=None, at=None,
):
    """Persist immutable intent, or return the original request on exact retry.

    ``service`` scopes are procedure/generator program run IDs;
    ``candidate_service`` scopes are Candidate/background program run IDs.
    Adapter request IDs are globally unique and have the empty SQL scope.
    Each parent/step pair fixes one child identity. Conflicts commit evidence
    before raising IdentityConflict; they never replace the original request.
    This internal helper returns (record, conflict) in its caller's transaction.
    """
    if channel not in _CHANNELS:
        raise ValueError("Unknown request channel.")
    text(request_id, "request_id")
    text(method, "method")
    accepted_at = finite_time(at)
    params = json_copy(params)
    if channel == "service" and not isinstance(params, dict):
        raise ValueError("ServiceRequest.params must be an object.")
    bindings = dict(evaluation_run_id=evaluation_run_id, actor_run_id=actor_run_id,
                    environment_version=environment_version, connection_id=connection_id,
                    parent_journal_id=parent_journal_id, step_key=step_key)
    for key, value in bindings.items():
        if value is not None:
            text(value, key)
    if (parent_journal_id is None) != (step_key is None):
        raise ValueError("parent_journal_id and step_key must be supplied together.")
    if channel == "adapter":
        if scope_id != "":
            raise ValueError("Adapter requests require the empty global scope.")
        text(environment_version, "environment_version")
    else:
        text(actor_run_id, "actor_run_id")
        if scope_id != actor_run_id:
            raise ValueError("Service request scope_id must equal actor_run_id.")
    content = dict(channel=channel, scope_id=scope_id, request_id=request_id,
                   method=method, params=params, **bindings)
    conflict = None
    row = db.execute(
        "SELECT journal_id FROM evaluation_requests WHERE channel=? AND scope_id=? AND request_id=?",
        (channel, scope_id, request_id),
    ).fetchone()
    original = None if row is None else _read_request(db, row["journal_id"])
    step = None if parent_journal_id is None else db.execute(
        "SELECT journal_id FROM evaluation_requests WHERE parent_journal_id=? AND step_key=?",
        (parent_journal_id, step_key),
    ).fetchone()
    # Detect changed explicit bindings before resolving them. Even an
    # unknown replacement reference is conflict evidence for a known ID.
    differing = original is not None and (
        original["method"] != method or encode(original["params"]) != encode(params)
        or any(value is not None and original[key] != value for key, value in bindings.items())
    )
    if differing:
        conflict = _conflict(db, original, content, "Request identity is already bound to different content.")
    elif original is None and step is not None:
        original = _read_request(db, step["journal_id"])
        conflict = _conflict(db, original, content, "Parent request step is already bound to another request.")
    else:
        content = _bind_request(db, content)
        digest = request_digest(content)
        if original is not None:
            if original["content_digest"] != digest:
                conflict = _conflict(db, original, content, "Request identity is already bound to different content.")
            else:
                result = original
        else:
            journal_id = "request-" + uuid4().hex
            params_blob = put_json(db, params)
            db.execute(
                """INSERT INTO evaluation_requests
                   (journal_id,channel,scope_id,request_id,method,evaluation_run_id,actor_run_id,
                    environment_version,connection_id,parent_journal_id,step_key,
                    params_blob,content_digest,accepted_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (journal_id, *(content[key] for key in _CONTENT_FIELDS), params_blob, digest, accepted_at),
            )
            result = _read_request(db, journal_id)
    return (original if conflict is not None else result), conflict


def accept_request(
    store, *, channel, scope_id, request_id, method, params,
    evaluation_run_id=None, actor_run_id=None, environment_version=None,
    connection_id=None, parent_journal_id=None, step_key=None, at=None,
):
    """Persist immutable intent; exact retries recover the original request."""
    with database(store) as db, transaction(db):
        result, conflict = _accept_request(
            db, channel=channel, scope_id=scope_id, request_id=request_id,
            method=method, params=params, evaluation_run_id=evaluation_run_id,
            actor_run_id=actor_run_id, environment_version=environment_version,
            connection_id=connection_id, parent_journal_id=parent_journal_id,
            step_key=step_key, at=at,
        )
    if conflict is not None:
        raise conflict
    return result



def _reconcile_request(db, journal_id, result, *, at=None):
    """Reconcile in the caller's transaction; commit before raising conflict.

    Returns ``(record, conflict)`` so a higher-level admission/result update can
    save its facts and the service return atomically without nested transactions.
    """
    result = validate_method_result(result)
    reconciled_at = finite_time(at)
    conflict = None
    original = _read_request(db, journal_id)
    if original["terminal"] is not None:
        # An older uncertainty reply may arrive after a confirmed reply.
        if result["outcome"] != "unconfirmed" and encode(original["terminal"]) != encode(result):
            conflict = _conflict(db, original, {"terminal": result}, "Terminal method result is already frozen.")
    elif result["outcome"] == "unconfirmed":
        db.execute("UPDATE evaluation_requests SET unconfirmed_json=? WHERE journal_id=?",
                   (encode(result), journal_id))
    else:
        if reconciled_at < original["accepted_at"]:
            raise ValueError("Terminal method result time cannot precede request acceptance.")
        db.execute("UPDATE evaluation_requests SET terminal_json=?,terminal_at=? WHERE journal_id=?",
                   (encode(result), reconciled_at, journal_id))
    return _read_request(db, journal_id), conflict


def reconcile_request(store, journal_id, result, *, at=None):
    """Advance uncertainty or freeze one terminal method result exactly once."""
    with database(store) as db, transaction(db):
        original = _read_request(db, journal_id)
        if "generator_trial_service" in original["progress"]:
            raise ValueError("Generator trial results are owned by the trial ledger.")
        record, conflict = _reconcile_request(db, journal_id, result, at=at)
    if conflict is not None:
        raise conflict
    return record


def save_request_progress(store, journal_id, progress):
    """Save recovery progress, preserving receipts owned by ledger services.

    Progress may change after method completion; it cannot change the frozen
    method result. Evidence ingestion, scoring, preparation and control services
    write their reserved receipts in the same transaction as the owned facts.
    """
    progress = json_copy(progress)
    if not isinstance(progress, dict):
        raise ValueError("Request progress must be an object.")
    conflict = None
    with database(store) as db, transaction(db):
        original = _read_request(db, journal_id)
        saved = original["progress"]
        for key in _OWNED_PROGRESS:
            if key in saved:
                if key in progress and encode(progress[key]) != encode(saved[key]):
                    conflict = _conflict(db, original, {"progress": progress}, f"{key} receipt is owned by its ledger service.")
                    break
                progress[key] = saved[key]
            elif key in progress:
                raise ValueError(f"{key} is reserved for its ledger service.")
        if conflict is None:
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode(progress), journal_id))
        record = _read_request(db, journal_id)
    if conflict is not None:
        raise conflict
    return record
