"""Immutable, actor-scoped Candidate channel envelopes.

Directions are Core-relative. These are trusted storage APIs, not an access
endpoint: the dispatcher must authorize every delivery and every replay. Schema
and ownership checks here prevent cross-actor evidence from being stored as a
valid delivery. Persisting outbound data is not proof that a process consumed it.
"""

from __future__ import annotations

import json

from ._evaluation_computations import _get_computation
from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _integer, _require_value
from ._evaluation_store import IdentityConflict, finite_time, get_actor, get_run, json_copy, put_json, read_json, record_issue, text
from ._evaluation_system_requests import _binding, _resolve_reply_handle, _started
from ._experiment_store import database, encode, transaction
from .sdk.candidate_protocol import validate_candidate_envelope


def _actor(db, actor_run_id):
    actor = get_actor(db, actor_run_id)
    if actor["managed"] or actor["role"] not in ("candidate", "background"):
        raise ValueError("Program channels require a non-managed Candidate or BackgroundProgram actor.")
    if actor["role"] == "background" and (actor["measurement_id"] is None or actor["candidate_run_id"] is not None):
        raise ValueError("Background program must own one measurement.")
    return actor


def _can_deliver_program(db, actor_run_id):
    actor = _actor(db, actor_run_id)
    run = get_run(db, actor["evaluation_run_id"])
    if actor["activity_ended_at"] is not None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
        return False
    if actor["role"] == "background":
        return True
    candidate = db.execute("SELECT * FROM evaluation_candidate_runs WHERE id=?", (actor["candidate_run_id"],)).fetchone()
    return candidate["close_requested_at"] is None and candidate["closed_at"] is None


def _message_view(db, row):
    envelope = read_json(db, row["envelope_blob"])
    if envelope["message_id"] != row["message_id"] or envelope["sequence"] != row["sequence"]:
        raise ValueError("Program message envelope identity integrity failure.")
    return {"actor_run_id": row["actor_run_id"], "direction": row["direction"],
            "message_id": row["message_id"], "sequence": row["sequence"],
            "envelope": envelope, "first_recorded_at": row["first_recorded_at"]}


def _read_program_message(db, actor_run_id, direction, message_id):
    """Read a verified record wrapper, including its immutable envelope."""
    _actor(db, actor_run_id)
    if direction not in ("inbound", "outbound"):
        raise ValueError("Program direction must be inbound or outbound.")
    row = db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction=? AND message_id=?",
                     (actor_run_id, direction, text(message_id, "message_id"))).fetchone()
    if row is None:
        raise ValueError("Unknown program message.")
    result = _message_view(db, row)
    validate_candidate_envelope(result["envelope"], direction=direction)
    return result


def _has_measurement_started(db, actor_run_id, measurement_id):
    actor = _actor(db, actor_run_id)
    if actor["role"] == "candidate":
        return _started(db, actor_run_id, measurement_id)
    if actor["measurement_id"] != measurement_id:
        return False
    row = db.execute("""SELECT 1 FROM evaluation_program_messages
        WHERE actor_run_id=? AND direction='outbound' AND message_id=?""",
        (actor_run_id, "background-started:" + measurement_id)).fetchone()
    return row is not None


def _conflict(db, actor, message, attempted):
    issue = record_issue(db, "program_message_identity_conflict", {
        "actor_run_id": actor["run_id"], "message": message, "attempted": attempted,
    }, evaluation_run_id=actor["evaluation_run_id"])
    return IdentityConflict(message, issue_id=issue)


def _outbound_owner(db, actor, envelope, at):
    payload = envelope["payload"]
    kind = payload["type"]
    first = db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' ORDER BY sequence LIMIT 1",
                       (actor["run_id"],)).fetchone()
    if first is None and kind != "program_started":
        raise ValueError("program_started must be the first outbound envelope.")
    if kind == "program_started":
        if first is not None:
            raise ValueError("This program already has its fixed startup envelope.")
        if (payload["program_run_id"] != actor["run_id"] or payload["role"] != actor["role"]
            or encode(payload["options"]) != encode(json.loads(actor["options_json"]))):
            raise ValueError("program_started differs from the fixed actor.")
    if actor["role"] == "background":
        _background_outbound_owner(db, actor, envelope, at)
        return
    measurement = task = binding = None
    if "measurement_id" in payload:
        measurement = _get_measurement(db, payload["measurement_id"])
        if (measurement["candidate_run_id"] != actor["candidate_run_id"]
            or measurement["evaluation_run_id"] != actor["evaluation_run_id"]):
            raise ValueError("Delivery measurement belongs to another Candidate run.")
        if at < measurement["created_at"]:
            raise ValueError("Delivery cannot precede its measurement admission.")
        task, binding = _binding(db, measurement, actor)
        if "decision" in payload and payload["decision"] not in binding["decisions"]:
            raise ValueError("Delivery decision is outside this ProgramBinding.")
        if kind != "measurement_started" and not _started(db, actor["run_id"], measurement["measurement_id"]):
            raise ValueError("This program has not joined the measurement.")
    if kind == "measurement_started":
        if (measurement["status"] != "running" or measurement["context_computation_id"] is None
            or payload["decisions"] != binding["decisions"] or _started(db, actor["run_id"], measurement["measurement_id"])):
            raise ValueError("measurement_started requires a newly opened authorized binding.")
        proof = _get_computation(db, measurement["context_computation_id"])
        if proof["output_blob"] is None or encode(payload["context"]) != encode(read_json(db, proof["output_blob"])):
            raise ValueError("measurement_started must use the frozen successful common context.")
        if at < proof["finished_at"]:
            raise ValueError("Measurement delivery cannot precede its context computation.")
    elif kind == "observation":
        if measurement["status"] != "running":
            raise ValueError("New observations require an open measurement.")
        decision = task["decisions"][payload["decision"]]
        if payload["available"]:
            _require_value(payload["data"], decision["observe"]["schema"], "observation.data")
        if "reply_handle" in payload:
            handle = _resolve_reply_handle(db, payload["reply_handle"], actor_run_id=actor["run_id"],
                                           measurement_id=measurement["measurement_id"], decision=payload["decision"], operation=payload["operation"])
            if at < handle["issued_at"]:
                raise ValueError("Observation delivery cannot precede its response allocation.")
        elif decision["call_mode"] not in ("proactive", "both") or decision["observe"].get("delivery", "on_request") != "continuous":
            raise ValueError("Unassociated observations need a proactive continuous decision.")
    elif kind in ("submission_received", "call_feedback", "call_query", "cancel_received"):
        from ._evaluation_calls import _get_call
        call = _get_call(db, payload["call_id"])
        if call["actor_run_id"] != actor["run_id"] or (measurement is not None and call["measurement_id"] != measurement["measurement_id"]):
            raise ValueError("Delivery call belongs to another actor/measurement.")
        if at < call["created_at"]:
            raise ValueError("Call delivery cannot precede its original submission.")
        if kind == "submission_received" and call["submission_id"] != payload["submission_id"]:
            raise ValueError("Submission acknowledgement differs from the saved call.")
        if kind == "call_feedback" and "data" in payload:
            submission = read_json(db, call["submission_blob"])
            response = task["decisions"][submission["decision"]].get("response")
            if response is None or payload["category"] == "status":
                raise ValueError("This feedback does not authorize business data.")
            _require_value(payload["data"], response["schema"], "call_feedback.data")
    elif kind == "reply_revoked":
        handle = db.execute("SELECT * FROM evaluation_reply_handles WHERE handle=?", (payload["reply_handle"],)).fetchone()
        if handle is None or handle["actor_run_id"] != actor["run_id"] or handle["measurement_id"] != measurement["measurement_id"]:
            raise ValueError("Revocation belongs to another actor/measurement.")
        request = db.execute("SELECT operation FROM evaluation_system_requests WHERE system_id=? AND request_id=?",
                             (handle["system_id"], handle["request_id"])).fetchone()
        from ._evaluation_system_requests import ReplyPermissionError
        try:
            _resolve_reply_handle(db, handle["handle"], actor_run_id=actor["run_id"], measurement_id=measurement["measurement_id"],
                                  decision=handle["decision"], operation=request["operation"])
        except ReplyPermissionError:
            pass
        else:
            raise ValueError("Cannot announce revocation of an active reply handle.")
    elif kind == "measurement_ended":
        if (measurement["status"] not in ("completed", "failed", "cancelled", "unsupported")
                or measurement["end_json"] is None or payload["reason"] != _measurement_end_reason(measurement)):
            raise ValueError("measurement_ended requires its confirmed original end and reason.")
        if at < json.loads(measurement["end_json"])["wall_time"]:
            raise ValueError("End notification cannot precede the confirmed measurement end.")
    elif kind == "reward":
        _authorize_reward(db, actor, envelope, at)
    elif kind in ("background_started", "background_ended"):
        raise ValueError("Only a BackgroundProgram can receive background notices.")


def _background_outbound_owner(db, actor, envelope, at):
    from ._background_programs import _assignments, _contexts
    from ._evaluation_calls import _get_call

    payload = envelope["payload"]
    kind, measurement_id = payload["type"], actor["measurement_id"]
    if kind in ("program_started", "interface_error"):
        return
    measurement = _get_measurement(db, measurement_id)
    if (payload.get("measurement_id") != measurement_id or measurement["evaluation_run_id"] != actor["evaluation_run_id"]
            or at < measurement["created_at"]):
        raise ValueError("Background delivery belongs to another measurement.")
    if kind == "background_started":
        if envelope["message_id"] != "background-started:" + measurement_id or measurement["status"] != "preparing":
            raise ValueError("BackgroundProgram activation requires its original preparing measurement.")
        assignments = _assignments(db, measurement)
        own = assignments.get(actor["binding"])
        if (own is None or own["actor_run_id"] != actor["run_id"]
                or any(not item["active"] or item["pending_journal_id"] is not None
                       or item["confirmed_boundary_json"] is None for item in assignments.values())):
            raise ValueError("BackgroundProgram activation requires all confirmed background controls.")
        context, _ = _contexts(db, measurement, at)[actor["binding"]]
        if encode(payload["context"]) != encode(context):
            raise ValueError("Background activation must deliver its own frozen context.")
        return
    if not _has_measurement_started(db, actor["run_id"], measurement_id):
        raise ValueError("BackgroundProgram has not joined the measurement.")
    if kind == "background_ended":
        if (envelope["message_id"] != "background-ended:" + measurement_id or measurement["status"] != "closing"
                or any(item["active"] or item["pending_journal_id"] is not None for item in _assignments(db, measurement).values())):
            raise ValueError("Background end notice requires confirmed control hand-off.")
    elif kind in ("submission_received", "call_feedback"):
        call = _get_call(db, payload["call_id"])
        if (call["actor_run_id"] != actor["run_id"] or call["measurement_id"] != measurement_id or at < call["created_at"]):
            raise ValueError("Background delivery call belongs to another actor or measurement.")
        if kind == "submission_received" and payload["submission_id"] != call["submission_id"]:
            raise ValueError("Background acknowledgement differs from the saved submission.")
        if kind == "call_feedback" and "data" in payload:
            raise ValueError("Background business feedback is unsupported.")
    else:
        raise ValueError("BackgroundProgram does not have authority for this delivery.")


def _measurement_end_reason(measurement):
    return "failed" if measurement["status"] == "failed" else measurement["closing_reason"]


def _authorize_reward(db, actor, envelope, at):
    from ._evaluation_schedules import _read_scheduled_computation

    payload = envelope["payload"]
    saved = _read_scheduled_computation(db, payload["reward_id"])
    proof = saved["proof"]
    if (envelope["message_id"] != "reward:" + payload["reward_id"] or saved["outcome"] != "reward"
            or proof["slot"] != "reward" or proof["measurement_id"] != payload["measurement_id"]
            or proof["decision"] != payload["decision"] or proof["at_end"] != payload["final"]
            or encode(saved["data"]) != encode(payload["data"])):
        raise ValueError("Reward must use the original successful scheduled computation.")
    if at < _get_computation(db, payload["reward_id"])["finished_at"]:
        raise ValueError("Reward delivery cannot precede its completed computation.")
    measurement = _get_measurement(db, payload["measurement_id"])
    if (measurement["evaluation_run_id"] != actor["evaluation_run_id"]
            or measurement["candidate_run_id"] != actor["candidate_run_id"]
            or not _started(db, actor["run_id"], payload["measurement_id"])):
        raise ValueError("Reward does not belong to this program's measurement.")
    _, binding = _binding(db, measurement, actor)
    if payload["decision"] not in binding["decisions"]:
        raise ValueError("Reward decision is outside this ProgramBinding.")


def _record_program_message(db, actor_run_id, direction, envelope, *, at=None, background_start=False):
    """Transaction-local write; caller must commit conflict evidence before raising."""
    actor = _actor(db, actor_run_id)
    envelope = json_copy(envelope)
    if direction not in ("inbound", "outbound"):
        raise ValueError("Program direction must be inbound or outbound.")
    if not isinstance(envelope, dict):
        raise ValueError("Program envelope must be an object.")
    identity = text(envelope.get("message_id"), "message_id")
    old = db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction=? AND message_id=?",
                     (actor_run_id, direction, identity)).fetchone()
    if old is not None:
        if encode(read_json(db, old["envelope_blob"])) != encode(envelope):
            return None, _conflict(db, actor, "Program message identity is bound to different content.", envelope)
        return _message_view(db, old), None
    envelope = validate_candidate_envelope(envelope, direction=direction)
    sequence = envelope["sequence"]
    latest = db.execute("SELECT sequence,first_recorded_at FROM evaluation_program_messages WHERE actor_run_id=? AND direction=? ORDER BY sequence DESC LIMIT 1",
                        (actor_run_id, direction)).fetchone()
    expected = 1 if latest is None else latest["sequence"] + 1
    if sequence > expected:
        raise ValueError("New messages must extend this direction's contiguous sequence.")
    occupied = db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction=? AND sequence=?",
                          (actor_run_id, direction, sequence)).fetchone()
    if occupied is not None:
        return None, _conflict(db, actor, "Program sequence is already bound to another message.", envelope)
    if sequence != expected:
        raise ValueError("New messages must extend this direction's contiguous sequence.")
    if get_run(db, actor["evaluation_run_id"])["sealed_at"] is not None:
        raise ValueError("A sealed Evaluation cannot acquire new program messages.")
    timestamp = finite_time(at)
    if direction == "outbound":
        kind = envelope["payload"]["type"]
        if kind == "background_started" and not background_start:
            raise ValueError("BackgroundProgram activation must open all channels together.")
        if not _can_deliver_program(db, actor_run_id) and not (kind == "background_ended" and actor["role"] == "background"):
            raise ValueError("Closed program runs cannot receive new deliveries.")
        _outbound_owner(db, actor, envelope, timestamp)
    if timestamp < max(actor["admitted_at"], latest["first_recorded_at"] if latest else actor["admitted_at"]):
        raise ValueError("Message time cannot precede actor admission or its earlier channel messages.")
    db.execute("""INSERT INTO evaluation_program_messages
        (actor_run_id,direction,message_id,sequence,envelope_blob,first_recorded_at) VALUES (?,?,?,?,?,?)""",
               (actor_run_id, direction, identity, sequence, put_json(db, envelope), timestamp))
    return _message_view(db, db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction=? AND message_id=?",
                                      (actor_run_id, direction, identity)).fetchone()), None


def record_program_message(store, actor_run_id, direction, envelope, *, at=None):
    with database(store) as db, transaction(db):
        result, conflict = _record_program_message(db, actor_run_id, direction, envelope, at=at)
    if conflict:
        raise conflict
    return result


def _append_program_message(db, actor_run_id, message_id, payload, *, at=None, background_start=False):
    """Allocate outbound sequence once; exact payload retries retain that sequence."""
    payload = json_copy(payload)
    old = db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' AND message_id=?",
                     (actor_run_id, text(message_id, "message_id"))).fetchone()
    sequence = old["sequence"] if old is not None else db.execute(
        "SELECT COALESCE(MAX(sequence),0)+1 FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound'",
        (actor_run_id,)).fetchone()[0]
    return _record_program_message(db, actor_run_id, "outbound", {"message_id": message_id, "sequence": sequence, "payload": payload},
                                   at=at, background_start=background_start)


def append_program_message(store, actor_run_id, message_id, payload, *, at=None):
    with database(store) as db, transaction(db):
        result, conflict = _append_program_message(db, actor_run_id, message_id, payload, at=at)
    if conflict:
        raise conflict
    return result


def read_program_messages(store, actor_run_id, *, direction, after_sequence=0, limit=100):
    """Trusted evidence query; authorization is checked again before wire replay."""
    _integer(after_sequence, 0, "after_sequence")
    _integer(limit, 1, "limit")
    if direction not in ("inbound", "outbound") or limit > 1000:
        raise ValueError("Invalid direction or page size (maximum 1000).")
    with database(store) as db:
        db.execute("BEGIN")
        _actor(db, actor_run_id)
        return [_message_view(db, row) for row in db.execute("""SELECT * FROM evaluation_program_messages
            WHERE actor_run_id=? AND direction=? AND sequence>? ORDER BY sequence LIMIT ?""",
            (actor_run_id, direction, after_sequence, limit))]
