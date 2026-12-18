"""Confirm callback advances from original wire replies and committed prefixes.

This bounded reconciliation applies only to the trusted create/external callback
provider. It performs no advance, polling or acknowledgement. The reported clock
stays on its original receipt; it is not adopted as a fresh current system clock.
"""

from __future__ import annotations

import json

from ._adapter_transport_contracts import validate_params
from ._content_identity import request_digest
from ._evaluation_callback_proofs import authenticated_poll_boundary
from ._evaluation_records import _boundary, _guard, _is_callback_binding, _journal_connection, _shape
from ._evaluation_requests import _read_request
from ._evaluation_store import finite_time, fixed_definition, json_copy, text
from ._experiment_store import database, encode, transaction


_FORMAT = "optpilot.callback-advance-receipt.v1"
_FIELDS = ("format", "journal_id", "poll_journal_id", "connection_id", "system_id", "coordinator_id",
           "binding", "result_digest", "boundary", "confirmed_at")


def _exact_clock_enabled(connection, environment):
    resolution = json.loads(connection["resolution_json"])
    return (environment["mode"] == "create" and json.loads(connection["session_json"])["clock_mode"] == "external"
            and _is_callback_binding(resolution)
            and "exact_system_clock" in json.loads(connection["adapter_description_json"])["extensions"])


def _poll_at_boundary(db, connection_id, boundary, *, system_time, newest):
    order = "DESC" if newest else "ASC"
    return db.execute(f"""SELECT journal_id,rowid AS poll_order FROM evaluation_requests
        WHERE channel='adapter' AND method='poll' AND connection_id=?
        AND json_type(progress_json,'$.record_ingestion') IS NOT NULL
        AND json_extract(progress_json,'$.record_ingestion.ingestion_boundary.position')=?
        AND json_extract(progress_json,'$.record_ingestion.ingestion_boundary.wall_time')=?
        AND (? IS NULL OR json_extract(terminal_json,'$.value.boundary.system_time')=?)
        ORDER BY rowid {order} LIMIT 1""",
        (connection_id, boundary["position"], boundary["wall_time"], system_time, system_time)).fetchone()


def _exact_clock_poll(db, connection_id, boundary, coordinator_id):
    """Attach the observed model clock only to its authenticated complete poll."""
    selected = _poll_at_boundary(db, connection_id, boundary, system_time=boundary.get("system_time"), newest=True)
    if selected is None:
        return None
    poll = _read_request(db, selected["journal_id"])
    connection = _journal_connection(db, poll)
    binding = json.loads(connection["resolution_json"])
    environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
    if not _exact_clock_enabled(connection, environment):
        return None
    _wire(poll, binding)
    _wire(_read_request(db, connection["open_journal_id"]), binding)
    clock = poll["terminal"]["value"]["boundary"]["system_time"]
    if clock is None:
        return None
    committed = authenticated_poll_boundary(db, poll, binding=binding, coordinator_id=coordinator_id)
    observed = {**committed, "system_time": clock}
    # Fresh authenticated polls can establish a measurement start after an
    # earlier measurement has ended. Keep that system snapshot monotone with
    # every advance already confirmed at or before this poll boundary.
    for row in db.execute("""SELECT r.journal_id FROM evaluation_requests r
        JOIN evaluation_connections c USING(connection_id)
        JOIN evaluation_requests p ON p.journal_id=json_extract(r.progress_json,'$.system_advance.poll_journal_id')
        WHERE c.system_id=? AND r.channel='adapter' AND r.method='advance'
          AND p.rowid<=? AND json_type(r.progress_json,'$.system_advance') IS NOT NULL ORDER BY r.rowid""",
                          (connection["system_id"], selected["poll_order"])):
        advance = _read_request(db, row["journal_id"])
        receipt = _validated_system_advance(db, advance)
        previous = receipt["boundary"]
        if (previous["wall_time"] <= observed["wall_time"] and previous["system_time"] is not None
                and previous["system_time"] > clock):
            raise ValueError("Authenticated Callback system clock regressed behind a confirmed advance.")
    return observed


def _wire(request, binding):
    marker = request["progress"].get("adapter_transport", {})
    received = marker.get("received", {})
    if (request["terminal"] is None or encode(marker.get("binding")) != encode(binding)
            or received.get("result_digest") != request_digest(request["terminal"])):
        raise ValueError("Advance evidence lacks its original matching Adapter wire receipt.")
    timestamp = finite_time(received["received_at"]) if type(received.get("received_at")) in (int, float) else None
    if timestamp is None or not request["accepted_at"] <= timestamp <= request["terminal_at"]:
        raise ValueError("Adapter wire receipt time is outside its original request lifetime.")


def _original(db, journal, binding, coordinator_id):
    if journal["channel"] != "adapter" or journal["method"] != "advance":
        raise ValueError("Expected an original Adapter advance journal.")
    validate_params("advance", journal["params"])
    connection = _journal_connection(db, journal)
    system = _guard(db, coordinator_id, connection["system_id"])
    environment = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
    if json.loads(connection["session_json"])["clock_mode"] != "external":
        raise ValueError("Callback advance confirmation requires an external system.")
    if environment["mode"] == "connect":
        from ._evaluation_records import _callback_collection

        if _callback_collection(db, connection["connection_id"]) is None:
            raise ValueError("Shared advance confirmation requires the authenticated callback stream.")
    terminal = journal["terminal"]
    if terminal is None or terminal["outcome"] != "ok":
        raise ValueError("Only a confirmed successful advance can acquire this receipt.")
    _wire(journal, binding)
    _wire(_read_request(db, connection["open_journal_id"]), binding)
    boundary = terminal["value"]
    _boundary(boundary)
    exact = journal["params"]["until"]
    if "to_system_time" in exact and (not _exact_clock_enabled(connection, environment)
            or boundary["system_time"] is None
            or not exact["from_system_time"] <= boundary["system_time"] <= exact["to_system_time"]):
        raise ValueError("Exact advance did not confirm a system time within its requested bounds.")
    if (boundary["position"] > system["last_position"] or boundary["wall_time"] < journal["accepted_at"]
            or boundary["wall_time"] > journal["terminal_at"]):
        raise ValueError("Advance boundary is outside its confirmed original request history.")
    return connection, boundary


def _proof(db, journal, original, poll_journal_id, binding, coordinator_id):
    connection, boundary = original
    poll = _read_request(db, poll_journal_id)
    if (poll["channel"] != "adapter" or poll["method"] != "poll"
            or any(poll[key] != connection[key] for key in ("connection_id", "environment_version", "evaluation_run_id"))):
        raise ValueError("Advance prefix must belong to its original connection and Evaluation.")
    _wire(poll, binding)
    committed = authenticated_poll_boundary(db, poll, binding=binding, coordinator_id=coordinator_id)
    if any(committed[key] != boundary[key] for key in ("position", "wall_time")):
        raise ValueError("Advance must match its exact original committed poll boundary.")
    if ("to_system_time" in journal["params"]["until"]
            and poll["terminal"]["value"]["boundary"]["system_time"] != boundary["system_time"]):
        raise ValueError("Exact advance requires the original poll to confirm the same system time.")
    return {"format": _FORMAT, "journal_id": journal["journal_id"], "poll_journal_id": poll_journal_id,
            "connection_id": connection["connection_id"], "system_id": connection["system_id"],
            "coordinator_id": coordinator_id, "binding": binding,
            "result_digest": request_digest(journal["terminal"]), "boundary": boundary}


def _validated_system_advance(db, journal):
    """Recheck a protected receipt in lifecycle's existing ledger snapshot."""
    saved = journal["progress"].get("system_advance")
    if saved is None:
        raise ValueError("Successful advance has not been confirmed against its committed callback prefix.")
    _shape(saved, _FIELDS, label="callback advance receipt")
    _shape(saved["binding"], ("provider_id", "deployment"), label="callback provider binding")
    text(saved["binding"]["provider_id"], "provider_id")
    if not isinstance(saved["binding"]["deployment"], dict):
        raise ValueError("Callback deployment must be a fixed object.")
    original = _original(db, journal, saved["binding"], saved["coordinator_id"])
    expected = _proof(db, journal, original, saved["poll_journal_id"], saved["binding"], saved["coordinator_id"])
    timestamp = finite_time(saved["confirmed_at"])
    if timestamp < max(journal["terminal_at"], expected["boundary"]["wall_time"]):
        raise ValueError("Advance confirmation precedes its original result or ingestion.")
    if encode(saved) != encode({**expected, "confirmed_at": timestamp}):
        raise ValueError("Saved advance receipt differs from its immutable original evidence.")
    return saved


def confirm_callback_advance(store, adapter_journal_id, *, provider_id, deployment, coordinator_id, at=None):
    """Apply one successful callback advance; retries preserve its original cut.

    The caller supplies the trusted launched provider identity. A matching
    terminal wire reply and exact gap-free Core prefix are required, including
    an original empty poll when no messages were emitted. Failed or unconfirmed
    results cannot establish this evidence. No public protocol fields change.
    """
    timestamp = finite_time(at)
    binding = {"provider_id": text(provider_id, "provider_id"), "deployment": json_copy(deployment)}
    if not isinstance(binding["deployment"], dict):
        raise ValueError("Callback deployment must be a fixed object.")
    with database(store) as db, transaction(db):
        journal = _read_request(db, adapter_journal_id)
        if "system_advance" in journal["progress"]:
            saved = _validated_system_advance(db, journal)
            if saved["binding"] != binding or saved["coordinator_id"] != coordinator_id:
                raise ValueError("Advance receipt belongs to its original provider and coordinator.")
            return saved
        original = _original(db, journal, binding, coordinator_id)
        _, boundary = original
        if timestamp < journal["terminal_at"]:
            raise ValueError("Advance confirmation cannot precede its original terminal reply.")
        clock = boundary["system_time"] if "to_system_time" in journal["params"]["until"] else None
        poll = _poll_at_boundary(db, journal["connection_id"], boundary, system_time=clock, newest=False)
        if poll is None:
            raise ValueError("Advance has no exact committed callback poll prefix; recover original ingestion first.")
        expected = _proof(db, journal, original, poll["journal_id"], binding, coordinator_id)
        result = {**expected, "confirmed_at": timestamp}
        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                   (encode({**journal["progress"], "system_advance": result}), adapter_journal_id))
        return result


__all__ = ["confirm_callback_advance"]
