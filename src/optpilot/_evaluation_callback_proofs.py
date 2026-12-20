"""Commit and deliver bounded Callback receipts from the original Core poll."""

from __future__ import annotations

from ._batch_coordinator import _committed_provider_receipt_db, _offset
from ._callback_receipts import (
    ACKNOWLEDGE_V2_MAX_BYTES,
    ACKNOWLEDGE_V2_MAX_MESSAGES,
    initial_prefix_digest,
    next_prefix_digest,
)
from ._content_identity import canonical_json_bytes, request_digest
from ._evaluation_records import _boundary, _guard, _journal_connection, _verified_callback_binding
from ._evaluation_requests import _read_request
from ._evaluation_store import read_json
from ._experiment_store import database, encode, transaction


def _head(db, connection_id, *, confirmed=False):
    constraint = " AND provider_generation IS NOT NULL" if confirmed else ""
    return db.execute(
        "SELECT * FROM evaluation_callback_poll_proofs WHERE connection_id=?" + constraint
        + " ORDER BY poll_order DESC LIMIT 1", (connection_id,),
    ).fetchone()


def uses_compact_receipts(store, connection, supported):
    with database(store) as db:
        compact = _head(db, connection["connection_id"]) is not None
    if compact and not supported:
        raise ValueError("The fixed Callback host lost its negotiated receipt capability.")
    # Keep a connection with existing V1 receipts on V1. An empty successful
    # poll also saves a cursor and has its own receipt generation.
    return compact or (supported and connection["poll_cursor"] is None)


def _binding(db, request, coordinator_id):
    if request["channel"] != "adapter" or request["method"] != "poll":
        raise ValueError("Compact Callback evidence requires an Adapter poll.")
    binding = _verified_callback_binding(request)
    if request["terminal"]["outcome"] != "ok":
        raise ValueError("Compact Callback evidence requires a successful poll.")
    connection = _journal_connection(db, request)
    if encode(binding) != connection["resolution_json"]:
        raise ValueError("Compact Callback proof belongs to another deployment.")
    _guard(db, coordinator_id, connection["system_id"])
    return binding, connection


def _page(db, request, ingested, binding, connection):
    def offset(cursor):
        return _offset(cursor, provider_id=binding["provider_id"], connection_id=connection["connection_id"],
                       cursor_kind="callback")

    value = request["terminal"]["value"]
    start, end = offset(request["params"]["after"]), offset(value["cursor"])
    messages = value["messages"]
    record_ids = ingested["record_ids"]
    cut = ingested["ingestion_boundary"]
    _boundary(cut)
    if (value["gap"] or value["cursor"] != ingested["cursor"] or value["boundary"] != ingested["reported_boundary"]
            or cut["system_time"] is not None or not request["terminal_at"] <= cut["wall_time"]
            or end - start != len(messages) or len(messages) != len(record_ids)
            or len(messages) > ACKNOWLEDGE_V2_MAX_MESSAGES or len(set(record_ids)) != len(record_ids)):
        raise ValueError("Compact Callback proof must match its exact committed poll slice and boundary.")
    identities = []
    for envelope, record_id in zip(messages, record_ids):
        record = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (record_id,)).fetchone()
        if (record is None or record["system_id"] != connection["system_id"]
                or not 1 <= record["position"] <= cut["position"]
                or encode(read_json(db, record["envelope_blob"])) != encode(envelope)):
            raise ValueError("Compact Callback evidence differs from its original message record.")
        identities.append({**{key: record[key] for key in ("message_id", "sender_id", "sequence", "position")},
                           "envelope_digest": request_digest(envelope)})
    return start, end, identities


def _receipt(request, ingested, binding, connection, coordinator_id, previous, page):
    start, end, identities = page
    binding_digest = request_digest(binding)
    connection_id, system_id = connection["connection_id"], connection["system_id"]
    previous_offset = previous["end_offset"] if previous is not None else 0
    if start != previous_offset:
        raise ValueError("Compact Callback poll does not extend its committed prefix.")
    base = previous["prefix_digest"] if previous is not None else initial_prefix_digest(
        binding_digest=binding_digest, coordinator_id=coordinator_id, system_id=system_id, connection_id=connection_id,
    )
    prefix = base
    for offset, item in enumerate(identities, start + 1):
        prefix = next_prefix_digest(prefix, offset, item)
    receipt = {"receipt_id": request["journal_id"], "provider_id": binding["provider_id"],
               "system_id": system_id, "connection_id": connection_id, "cursor": ingested["cursor"],
               "boundary": ingested["ingestion_boundary"], "binding_digest": binding_digest, "start_offset": start,
               "end_offset": end, "base_digest": base, "prefix_digest": prefix, "messages": identities}
    if len(canonical_json_bytes(receipt)) > ACKNOWLEDGE_V2_MAX_BYTES:
        raise ValueError("Compact Callback receipt exceeds its private byte limit.")
    return receipt


def record_compact_poll(db, request, ingested, *, coordinator_id):
    """Write the proof in the same transaction as the original poll ingestion."""
    binding, connection = _binding(db, request, coordinator_id)
    connection_id = connection["connection_id"]
    previous = _head(db, connection_id)
    if previous is None and connection["poll_cursor"] is not None:
        raise ValueError("Cannot insert a compact proof after legacy Callback ingestion.")
    page = _page(db, request, ingested, binding, connection)
    receipt = _receipt(request, ingested, binding, connection, coordinator_id, previous, page)
    for offset, record_id in enumerate(ingested["record_ids"], receipt["start_offset"] + 1):
        if db.execute("SELECT 1 FROM evaluation_callback_prefix_records WHERE connection_id=? AND record_id=?",
                      (connection_id, record_id)).fetchone() is not None:
            raise ValueError("A compact Callback prefix cannot reuse a Core record within one connection.")
        db.execute("INSERT INTO evaluation_callback_prefix_records VALUES (?,?,?)", (connection_id, offset, record_id))
    db.execute("""INSERT INTO evaluation_callback_poll_proofs
        (poll_journal_id,connection_id,start_offset,end_offset,base_digest,prefix_digest,request_digest)
        VALUES (?,?,?,?,?,?,?)""", (receipt["receipt_id"], connection_id, receipt["start_offset"], receipt["end_offset"],
                                     receipt["base_digest"], receipt["prefix_digest"], request_digest(receipt)))


def _saved_receipt(db, saved, request, binding, coordinator_id):
    fixed_binding, connection = _binding(db, request, coordinator_id)
    if fixed_binding != binding or connection["connection_id"] != saved["connection_id"]:
        raise ValueError("Compact Callback evidence belongs to another connection or deployment.")
    ingested = request["progress"]["record_ingestion"]
    page = _page(db, request, ingested, binding, connection)
    previous = db.execute("""SELECT end_offset,prefix_digest FROM evaluation_callback_poll_proofs
        WHERE connection_id=? AND poll_order<? ORDER BY poll_order DESC LIMIT 1""",
        (saved["connection_id"], saved["poll_order"])).fetchone()
    receipt = _receipt(request, ingested, binding, connection, coordinator_id, previous, page)
    records = db.execute("""SELECT record_id FROM evaluation_callback_prefix_records
        WHERE connection_id=? AND offset>? AND offset<=? ORDER BY offset""",
        (saved["connection_id"], receipt["start_offset"], receipt["end_offset"]))
    if ([row[0] for row in records] != ingested["record_ids"]
            or any(saved[key] != receipt[key] for key in ("start_offset", "end_offset", "base_digest", "prefix_digest"))
            or saved["request_digest"] != request_digest(receipt)):
        raise ValueError("Saved compact Callback evidence differs from the original poll.")
    return receipt


def authenticated_poll_boundary(db, request, *, binding, coordinator_id):
    saved = db.execute("SELECT * FROM evaluation_callback_poll_proofs WHERE poll_journal_id=?",
                       (request["journal_id"],)).fetchone()
    if saved is not None:
        if saved["provider_generation"] is None:
            raise ValueError("Compact Callback poll has no confirmed provider receipt.")
        return _saved_receipt(db, saved, request, binding, coordinator_id)["boundary"]
    if _head(db, request["connection_id"]) is not None:
        raise ValueError("Compact Callback poll lacks its committed proof.")
    return _committed_provider_receipt_db(db, request["journal_id"], **binding,
                                          coordinator_id=coordinator_id, cursor_kind="callback")["boundary"]


def _matches(status, saved):
    return (isinstance(status, dict) and set(status) == {
        "receipt_id", "generation", "end_offset", "prefix_digest", "request_digest",
    } and status["receipt_id"] == saved["poll_journal_id"] and type(status["generation"]) is int
        and status["generation"] > 0 and type(status["end_offset"]) is int
        and all(status[key] == saved[key] for key in ("end_offset", "prefix_digest", "request_digest")))


def verify_provider_head(store, host, connection_id):
    """Check that the authenticated provider is at a known committed Core cut."""
    status = host.acknowledgement_status(connection_id)
    with database(store) as db:
        db.execute("BEGIN")
        confirmed = _head(db, connection_id, confirmed=True)
        if status is None:
            if confirmed is None:
                return
        elif isinstance(status, dict) and isinstance(status.get("receipt_id"), str):
            proof = db.execute("""SELECT * FROM evaluation_callback_poll_proofs
                WHERE connection_id=? AND poll_journal_id=?""", (connection_id, status["receipt_id"])).fetchone()
            if proof is not None and _matches(status, proof):
                if confirmed is not None and proof["poll_order"] == confirmed["poll_order"]:
                    if status["generation"] == confirmed["provider_generation"]:
                        return
                if proof["provider_generation"] is None and (confirmed is None or (
                        proof["poll_order"] > confirmed["poll_order"]
                        and status["generation"] > confirmed["provider_generation"])):
                    return
    raise ValueError("Callback provider history differs from the committed Core receipt history.")


def deliver_pending_proofs(store, host, connection_id, *, coordinator_id):
    """Repair unsent or lost replies, in the original Core ingestion order."""
    binding = {"provider_id": host.provider_id, "deployment": host.deployment}
    while True:
        with database(store) as db:
            db.execute("BEGIN")
            saved = db.execute("""SELECT * FROM evaluation_callback_poll_proofs
                WHERE connection_id=? AND provider_generation IS NULL ORDER BY poll_order LIMIT 1""",
                (connection_id,)).fetchone()
            if saved is None:
                return
            request = _read_request(db, saved["poll_journal_id"])
            if "callback_sources" not in request["progress"]:
                raise ValueError("Compact Callback poll still requires original source evidence.")
            receipt = _saved_receipt(db, saved, request, binding, coordinator_id)
        status = host.acknowledge_v2(receipt)
        if not _matches(status, saved):
            raise ValueError("Callback provider acknowledgement differs from the committed Core proof.")
        with database(store) as db, transaction(db):
            existing = db.execute("SELECT provider_generation FROM evaluation_callback_poll_proofs WHERE poll_order=?",
                                  (saved["poll_order"],)).fetchone()[0]
            if existing is not None:
                if existing != status["generation"]:
                    raise ValueError("Callback provider changed the generation of an original receipt.")
                continue
            previous = _head(db, connection_id, confirmed=True)
            if previous is not None and (previous["provider_generation"] >= status["generation"]
                                         or previous["poll_order"] >= saved["poll_order"]):
                raise ValueError("Callback provider acknowledgement generation regressed.")
            db.execute("UPDATE evaluation_callback_poll_proofs SET provider_generation=? WHERE poll_order=?",
                       (status["generation"], saved["poll_order"]))
