"""Build private batch receipts from committed Core poll ingestion only."""

from __future__ import annotations

from ._content_identity import request_digest
from ._evaluation_records import _guard
from ._evaluation_requests import _read_request
from ._evaluation_store import read_json, text
from ._experiment_store import database, encode


def _offset(cursor, *, provider_id, connection_id, cursor_kind="batch"):
    if cursor is None:
        return 0
    if cursor_kind not in ("batch", "callback"):
        raise ValueError("Unknown private provider cursor format.")
    prefix = cursor_kind + ":" + provider_id + ":" + connection_id + ":"
    if not isinstance(cursor, str) or not cursor.startswith(prefix):
        raise ValueError("Batch poll cursor belongs to another provider/connection.")
    value = cursor[len(prefix):]
    if not value.isascii() or not value.isdecimal() or len(value) > 18 or str(int(value)) != value:
        raise ValueError("Invalid batch outbox offset.")
    return int(value)


def committed_batch_receipt(store, poll_journal_id, *, provider_id, deployment, coordinator_id):
    return _committed_provider_receipt(store, poll_journal_id, provider_id=provider_id,
        deployment=deployment, coordinator_id=coordinator_id, cursor_kind="batch")


def committed_callback_receipt(store, poll_journal_id, *, provider_id, deployment, coordinator_id):
    return _committed_provider_receipt(store, poll_journal_id, provider_id=provider_id,
        deployment=deployment, coordinator_id=coordinator_id, cursor_kind="callback")


def _committed_provider_receipt(store, poll_journal_id, *, provider_id, deployment, coordinator_id, cursor_kind):
    """Return the exact saved ingestion boundary, even on a later retry.

    Provider outbox offsets order only the envelopes returned by that provider.
    Message positions are read separately from committed Core records. Empty
    polls can therefore confirm a later control boundary at the same cursor.
    """
    text(provider_id, "provider_id")
    with database(store) as db:
        db.execute("BEGIN")
        return _committed_provider_receipt_db(db, poll_journal_id, provider_id=provider_id,
            deployment=deployment, coordinator_id=coordinator_id, cursor_kind=cursor_kind)


def _committed_provider_receipt_db(db, poll_journal_id, *, provider_id, deployment, coordinator_id, cursor_kind):
    """Verify the committed prefix in the caller's existing snapshot/transaction."""
    text(provider_id, "provider_id")
    binding = {"provider_id": provider_id, "deployment": deployment}
    selected = _read_request(db, poll_journal_id)
    connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?",
                            (selected["connection_id"],)).fetchone()
    if selected["channel"] != "adapter" or selected["method"] != "poll" or connection is None:
        raise ValueError("A batch receipt requires a saved Adapter poll.")
    _guard(db, coordinator_id, connection["system_id"])
    receipt = selected["progress"].get("record_ingestion")
    if receipt is None:
        raise ValueError("Batch poll has not committed its Core ingestion.")
    cut = receipt["ingestion_boundary"]
    end = _offset(receipt["cursor"], provider_id=provider_id, connection_id=connection["connection_id"], cursor_kind=cursor_kind)
    prefix = {}
    journals = db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' AND method='poll' AND connection_id=?",
                          (connection["connection_id"],)).fetchall()
    for row in journals:
        request = _read_request(db, row[0])
        ingested = request["progress"].get("record_ingestion")
        if ingested is None:
            continue
        boundary = ingested["ingestion_boundary"]
        if boundary["position"] > cut["position"] or boundary["wall_time"] > cut["wall_time"]:
            continue
        terminal = request["terminal"]
        marker = request["progress"].get("adapter_transport", {})
        if (terminal is None or terminal["outcome"] != "ok" or marker.get("binding") != binding
                or marker.get("received", {}).get("result_digest") != request_digest(terminal)):
            raise ValueError("Batch ingestion lacks a matching validated Adapter wire receipt.")
        value = terminal["value"]
        if value["gap"]:
            raise ValueError("Cannot acknowledge a complete batch prefix with a recorded gap.")
        start = _offset(request["params"]["after"], provider_id=provider_id, connection_id=connection["connection_id"], cursor_kind=cursor_kind)
        stop = _offset(value["cursor"], provider_id=provider_id, connection_id=connection["connection_id"], cursor_kind=cursor_kind)
        if stop - start != len(value["messages"]) or len(ingested["record_ids"]) != len(value["messages"]):
            raise ValueError("Batch poll cursor does not describe its exact ingested outbox slice.")
        for index, (envelope, record_id) in enumerate(zip(value["messages"], ingested["record_ids"]), start + 1):
            if index > end:
                continue
            record = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (record_id,)).fetchone()
            if (record is None or record["system_id"] != connection["system_id"] or record["position"] > cut["position"]
                    or encode(read_json(db, record["envelope_blob"])) != encode(envelope)):
                raise ValueError("Batch acknowledgement differs from the committed message record.")
            item = {key: record[key] for key in ("message_id", "sender_id", "sequence", "position")}
            if index in prefix and prefix[index] != item:
                raise ValueError("Batch outbox offset has conflicting committed message identities.")
            prefix[index] = item
    if len(prefix) != end or any(index not in prefix for index in range(1, end + 1)):
        raise ValueError("Core has not ingested the complete batch outbox prefix.")
    return {"receipt_id": poll_journal_id, "provider_id": provider_id, "system_id": connection["system_id"],
            "connection_id": connection["connection_id"], "cursor": receipt["cursor"], "boundary": cut,
            "messages": [prefix[index] for index in range(1, end + 1)]}
