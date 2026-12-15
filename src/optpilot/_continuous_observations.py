"""Derive continuous observation inputs from fixed records and delivery grants."""
from __future__ import annotations

import json

from ._evaluation_records import _record_view, _shape
from ._evaluation_sources import _bounds, _call_identity, _senders, resolve_function_sources
from ._evaluation_store import read_json, text
from ._experiment_store import database, encode


_REQUEST = ("reply_handle", "request_revision", "original_record_id")
_FIELDS = {"join": ("poll_journal_id",), "catchup": ("poll_journal_id",),
           "record": ("record_id",), "gap": ("issue_id",)}


def validate_continuous_trigger(trigger):
    kind = trigger.get("kind") if isinstance(trigger, dict) else None
    if kind not in _FIELDS:
        raise ValueError("Unknown closed continuous observation trigger.")
    request = "reply_handle" in trigger
    _shape(trigger, ("kind", *_FIELDS[kind], *(_REQUEST if request else ())), label="continuous trigger")
    if (kind == "join" and request) or (kind == "catchup" and not request):
        raise ValueError("join is proactive; catchup belongs to an assigned request.")
    for name in _FIELDS[kind]:
        text(trigger[name], name)
    if request:
        text(trigger["reply_handle"], "reply_handle")
        text(trigger["original_record_id"], "original_record_id")
        if type(trigger["request_revision"]) is not int or trigger["request_revision"] < 1:
            raise ValueError("Request revision must be positive.")
    return trigger


def _scope(cause):
    return tuple(cause[key] for key in ("actor_run_id", "measurement_id", "decision", "assignment_id", "assignment_revision")) + (cause["trigger"].get("reply_handle"),)


def _rows(db, base):
    from ._evaluation_projections import _saved_plan, _FORMAT
    actor, measurement, decision, assignment, revision, handle = _scope(base)
    rows = db.execute("""SELECT * FROM evaluation_computations WHERE purpose='decision_observe'
        AND CASE WHEN json_valid(cause_key) THEN
            json_extract(cause_key,'$.format')=?
            AND json_extract(cause_key,'$.actor_run_id')=?
            AND json_extract(cause_key,'$.measurement_id')=?
            AND json_extract(cause_key,'$.decision')=?
            AND json_extract(cause_key,'$.assignment_id')=?
            AND json_extract(cause_key,'$.assignment_revision')=?
            AND json_extract(cause_key,'$.trigger.reply_handle') IS ?
        ELSE 0 END""", (_FORMAT, actor, measurement, decision, assignment, revision, handle))
    found = [(row, _saved_plan(db, row)) for row in rows]
    # The order is derivable from immutable trigger semantics and boundaries;
    # it must not depend on SQLite rowids or the time a process resumed a row.
    def order(item):
        cause = item[1]["cause"]
        kind = cause["trigger"]["kind"]
        phase = 0 if kind == "request" else 1 if kind in ("join", "catchup") else 2
        return phase, _rank(cause["read_at"]), int(kind == "gap"), cause["identity"]
    return sorted(found, key=order)


def _settled(db, cause):
    from ._evaluation_projections import _delivery
    if _delivery(db, cause) is not None:
        return True
    for issue in db.execute("SELECT evidence_blob FROM evaluation_evidence_issues WHERE kind='projection_delivery_suppressed'"):
        if read_json(db, issue[0]).get("projection_id") == cause["identity"]:
            return True
    return False


def current_observation_authority(db, cause):
    """A current grant is independent of an immutable saved input or result."""
    from ._evaluation_program_messages import _can_deliver_program, _has_measurement_started
    from ._evaluation_projections import _definition
    from ._evaluation_system_requests import _resolve_reply_handle
    try:
        actor, measurement, _, decision, assignment = _definition(db, cause["actor_run_id"], cause["measurement_id"], cause["decision"])
        connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?", (measurement["connection_id"],)).fetchone()
        scope = json.loads(assignment["granted_scope_json"])
        if (not _can_deliver_program(db, actor["run_id"]) or measurement["status"] != "running"
                or not _has_measurement_started(db, actor["run_id"], measurement["measurement_id"])
                or assignment["assignment_id"] != cause["assignment_id"]
                or assignment["revision"] != cause["assignment_revision"]
                or not assignment["active"] or assignment["pending_journal_id"] is not None
                or assignment["confirmed_boundary_json"] is None or cause["decision"] not in scope["decisions"]
                or connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None):
            return False
        trigger = cause["trigger"]
        if "reply_handle" in trigger:
            resolved = _resolve_reply_handle(db, trigger["reply_handle"], actor_run_id=actor["run_id"],
                measurement_id=measurement["measurement_id"], decision=cause["decision"], operation=cause["notice"]["operation"])
            return (resolved["assignment_id"] == cause["assignment_id"]
                    and resolved["assignment_revision"] == cause["assignment_revision"]
                    and resolved["request_revision"] == trigger["request_revision"])
        return decision["call_mode"] in ("proactive", "both") and decision["observe"].get("delivery", "on_request") == "continuous"
    except ValueError:
        return False


def _join(db, actor_id, measurement_id):
    for row in db.execute("SELECT * FROM evaluation_program_messages WHERE actor_run_id=? AND direction='outbound' ORDER BY sequence", (actor_id,)):
        value = read_json(db, row["envelope_blob"])
        if value["payload"]["type"] == "measurement_started" and value["payload"]["measurement_id"] == measurement_id:
            return row
    raise ValueError("Continuous observation requires the original measurement_started.")


def _poll_cut(db, measurement, journal_id):
    from ._evaluation_requests import _read_request
    request = _read_request(db, journal_id)
    if (request["channel"] != "adapter" or request["method"] != "poll"
            or request["connection_id"] != measurement["connection_id"]
            or request["evaluation_run_id"] != measurement["evaluation_run_id"]
            or request["environment_version"] != measurement["environment_version"]
            or request["terminal"] is None or request["terminal"]["outcome"] != "ok"
            or "record_ingestion" not in request["progress"]):
        raise ValueError("Continuous enrollment requires a committed original connection poll receipt.")
    return request["progress"]["record_ingestion"]


def _rank(cut):
    return cut["position"], cut["wall_time"]


def _record_matches(db, measurement, declaration, streams, context, record):
    if record["sender_id"] not in streams or record["system_id"] != measurement["system_id"]:
        return False
    body = record["payload"]
    for source in declaration["sources"].values():
        if source["kind"] not in ("events", "calls"):
            continue
        lower, upper = _bounds(source, context, "observe")
        if record["position"] > upper["position"] or (lower is not None and record["position"] <= lower["position"]):
            continue
        if source["kind"] == "events":
            if body["type"] == "event" and body["event"] == source["name"]:
                return True
        elif body["type"] in ("call", "call_status", "call_progress", "call_result"):
            call_id = body.get("call_id") or body.get("snapshot", {}).get("call_id")
            operation, owner = _call_identity(db, measurement, call_id, upper, streams)
            if operation == source["name"] and (source.get("origin", "measurement") == "system" or owner == measurement["measurement_id"]):
                return True
    return False


def _gap_cut(db, measurement, issue_id):
    row = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=? AND kind='poll_gap'", (issue_id,)).fetchone()
    if row is None or row["system_id"] != measurement["system_id"]:
        raise ValueError("Gap trigger requires the original system poll_gap issue.")
    evidence = read_json(db, row["evidence_blob"])
    receipt = _poll_cut(db, measurement, evidence["poll_journal_id"])
    if issue_id not in receipt["issue_ids"] or evidence["ingestion_boundary"] != receipt["ingestion_boundary"]:
        raise ValueError("Gap issue differs from its protected original ingestion receipt.")
    return evidence["ingestion_boundary"]


def _base(db, actor_id, measurement_id, decision, handle, kind, frozen_assignment=None):
    from ._evaluation_projections import _definition
    from ._evaluation_system_requests import _resolve_reply_handle
    _, measurement, _, definition, assignment = _definition(db, actor_id, measurement_id, decision)
    if definition["observe"].get("delivery", "on_request") != "continuous":
        raise ValueError("Continuous observation requires the authored continuous delivery.")
    trigger = {"kind": kind}
    operation = None
    if handle is not None:
        saved = db.execute("SELECT h.*,r.operation FROM evaluation_reply_handles h JOIN evaluation_system_requests r USING(system_id,request_id) WHERE h.handle=?", (handle,)).fetchone()
        if saved is None:
            raise ValueError("Unknown reply handle.")
        resolved = _resolve_reply_handle(db, handle, actor_run_id=actor_id, measurement_id=measurement_id, decision=decision,
                                         operation=saved["operation"], require_active=False)
        assignment_id, revision = resolved["assignment_id"], resolved["assignment_revision"]
        trigger.update({key: resolved[value] for key, value in (("reply_handle", "handle"), ("request_revision", "request_revision"), ("original_record_id", "original_record_id"))})
        operation = resolved["operation"]
    else:
        assignment_id, revision = assignment["assignment_id"], assignment["revision"]
        if definition["call_mode"] not in ("proactive", "both"):
            raise ValueError("Unassociated continuous observations require proactive authority.")
    if frozen_assignment is not None:
        frozen_id, frozen_revision = frozen_assignment
        if assignment_id != frozen_id:
            raise ValueError("Historical observation belongs to another assignment.")
        found = False
        for row in db.execute("SELECT progress_json FROM evaluation_requests WHERE channel='adapter' AND method='set_access'"):
            receipt = json.loads(row[0]).get("control_change", {})
            if receipt.get("assignment_id") == frozen_id and receipt.get("revision") == frozen_revision and receipt.get("confirmed") and receipt.get("active"):
                found = True
        if not found or (handle is not None and revision != frozen_revision):
            raise ValueError("Historical observation lacks its confirmed original assignment revision.")
        revision = frozen_revision
    base = {"kind": "observation", "actor_run_id": actor_id, "measurement_id": measurement_id, "decision": decision,
            "assignment_id": assignment_id, "assignment_revision": revision, "trigger": trigger}
    return base, measurement, definition["observe"], operation


def _enrollment_kind(db, measurement, handle):
    if handle is None:
        return "join"
    # A new recipient of an older request first reads the immutable request
    # cut, then obtains the current authorized data as required for handover.
    original = db.execute("""SELECT r.position,r.wall_time,EXISTS(
        SELECT 1 FROM evaluation_reply_handles prior WHERE prior.system_id=h.system_id
        AND prior.request_id=h.request_id AND prior.request_revision<h.request_revision
        ) AS transferred
        FROM evaluation_reply_handles h
        JOIN evaluation_system_requests s USING(system_id,request_id)
        JOIN evaluation_message_records r ON r.record_id=s.original_record_id
        WHERE h.handle=?""", (handle,)).fetchone()
    start = json.loads(measurement["start_json"])
    return "catchup" if original["transferred"] or _rank(original) < _rank(start) else "request"


def _context(measurement, decision, cut):
    return {"measurement_id": measurement["measurement_id"], "measurement_start": json.loads(measurement["start_json"]),
            "measurement_end": None, "read_at": cut, "interval": {"start": cut, "end": cut}, "decision": decision}


def _continuous_plan(db, actor_id, measurement_id, decision, sender_ids, trigger, *, reply_handle=None, recover=True, active=True, frozen_assignment=None):
    from ._evaluation_projections import _cause, _find, _projection_identity, _saved_plan
    if not isinstance(trigger, dict) or trigger.get("kind") not in _FIELDS:
        raise ValueError("Expected a closed continuous trigger selector.")
    kind = trigger["kind"]
    _shape(trigger, ("kind", *_FIELDS[kind]), label="continuous trigger selector")
    base, measurement, declaration, operation = _base(db, actor_id, measurement_id, decision, reply_handle, kind, frozen_assignment)
    base["trigger"].update({key: trigger[key] for key in _FIELDS[kind]})
    validate_continuous_trigger(base["trigger"])
    identity = _projection_identity(base)
    previous = _find(db, identity) if recover else None
    if previous is not None:
        return _saved_plan(db, previous)
    rows = _rows(db, base)
    if not active:
        for index, (_, original) in enumerate(rows):
            if original["cause"]["identity"] == identity:
                rows = rows[:index]
                break
    joined = _join(db, actor_id, measurement_id)
    if kind in ("join", "catchup"):
        if kind != _enrollment_kind(db, measurement, reply_handle):
            raise ValueError("A live request takes updates from its original source records.")
        cut = _poll_cut(db, measurement, trigger["poll_journal_id"])["ingestion_boundary"]
        minimum = joined["first_recorded_at"]
        if reply_handle is not None:
            minimum = max(minimum, db.execute("SELECT issued_at FROM evaluation_reply_handles WHERE handle=?", (reply_handle,)).fetchone()[0])
        if cut["wall_time"] < minimum:
            raise ValueError("Enrollment poll precedes program join or reply allocation.")
        if active:
            current = json.loads(db.execute("SELECT boundary_json FROM evaluation_systems WHERE system_id=?", (measurement["system_id"],)).fetchone()[0])
            if cut != current:
                raise ValueError("Enrollment poll is not the connection's current committed boundary.")
    elif kind == "record":
        row = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (trigger["record_id"],)).fetchone()
        if row is None:
            raise ValueError("Unknown continuous source record.")
        record = _record_view(db, row)
        cut = {key: record[key] for key in ("position", "wall_time", "system_time")}
    else:
        cut = _gap_cut(db, measurement, trigger["issue_id"])
    context = _context(measurement, decision, cut)
    streams = _senders(db, measurement, sender_ids)
    if kind == "record" and not _record_matches(db, measurement, declaration, streams, context, record):
        raise ValueError("Record does not match this scope's exact declared Sources.")
    source = resolve_function_sources(db, measurement_id, slot="observe", context=context, sender_ids=sender_ids,
        decision=decision, request_record_id=base["trigger"].get("original_record_id"))
    notice = {"type": "observation", "measurement_id": measurement_id, "decision": decision,
              "observation_id": "observation-" + identity, "phase": "initial" if kind == "join" else "update", "available": False}
    if reply_handle is not None:
        notice.update(reply_handle=reply_handle, operation=operation)
    cause = _cause(base, source, sender_ids=sender_ids, notice=notice, read_at=cut)
    plan = {"cause": cause, "source": source}
    if active:
        if not current_observation_authority(db, cause):
            raise ValueError("Continuous observation has no current assignment authority.")
        if any(not _settled(db, item[1]["cause"]) for item in rows):
            raise ValueError("An earlier observation in this scope is still pending.")
        kinds = [item[1]["cause"]["trigger"]["kind"] for item in rows]
        if kind == "catchup" and "request" not in kinds:
            raise ValueError("Request initial observation must settle before catchup.")
        if kind == "join" and rows:
            raise ValueError("Proactive scope already has an enrollment.")
        if kind in ("record", "gap"):
            if _enrollment_kind(db, measurement, reply_handle) not in kinds:
                raise ValueError("Continuous enrollment must settle before source updates.")
            next_trigger = _next_source_trigger(db, base, measurement, declaration, streams, rows)
            if next_trigger != trigger:
                raise ValueError("Update is not the next matching source trigger in this scope.")
    if kind == "gap":
        before = rows[-1][1]["source"]["input"]["sources"] if rows else {}
        if not any(name in before and before[name]["available"] and not value["available"]
                   and name in source["evidence"]["gaps"] for name, value in source["input"]["sources"].items()):
            raise ValueError("Gap does not change an available declared record Source.")
    return plan


def _next_source_trigger(db, base, measurement, declaration, streams, rows):
    # Strict admission plus immutable trigger order gives the saved predecessor;
    # no mutable cursor, SQLite rowid, or explicit predecessor field is needed.
    last = rows[-1][1]
    lower = last["cause"]["read_at"]
    source_kinds = {source["kind"] for source in declaration["sources"].values()}
    payload_types = []
    if "events" in source_kinds:
        payload_types.append("event")
    if "calls" in source_kinds:
        payload_types.extend(("call", "call_status", "call_progress", "call_result"))
    if not payload_types or not streams:
        return None

    candidates = []
    placeholders = ",".join("?" for _ in payload_types)
    rows = db.execute(f"""SELECT * FROM evaluation_message_records
        WHERE system_id=? AND position>? AND payload_type IN ({placeholders}) ORDER BY position""",
        (measurement["system_id"], lower["position"], *payload_types))
    for row in rows:
        if row["sender_id"] not in streams:
            continue
        record = _record_view(db, row)
        cut = {key: record[key] for key in ("position", "wall_time", "system_time")}
        context = _context(measurement, base["decision"], cut)
        if _record_matches(db, measurement, declaration, streams, context, record):
            candidates.append((_rank(cut), 0, {"kind": "record", "record_id": row["record_id"]}))
            break
    for row in db.execute("SELECT * FROM evaluation_evidence_issues WHERE system_id=? AND kind='poll_gap'", (measurement["system_id"],)):
        try:
            cut = _gap_cut(db, measurement, row["issue_id"])
        except ValueError:
            continue
        if _rank(cut) <= _rank(lower):
            continue
        source = resolve_function_sources(db, measurement["measurement_id"], slot="observe", context=_context(measurement, base["decision"], cut),
            sender_ids=list(streams), decision=base["decision"], request_record_id=base["trigger"].get("original_record_id"))
        before = last["source"]["input"]["sources"]
        if any(before[name]["available"] and not source["input"]["sources"][name]["available"] for name in source["evidence"]["gaps"]):
            candidates.append((_rank(cut), 1, {"kind": "gap", "issue_id": row["issue_id"]}))
    return min(candidates, key=lambda item: (item[0], item[1], encode(item[2])))[2] if candidates else None


def read_continuous_observation_input(store, actor_run_id, *, measurement_id, decision, sender_ids, trigger, reply_handle=None):
    with database(store) as db:
        db.execute("BEGIN")
        return _continuous_plan(db, actor_run_id, measurement_id, decision, sender_ids, trigger, reply_handle=reply_handle)


def read_next_continuous_observation_input(store, actor_run_id, *, measurement_id, decision, sender_ids, poll_journal_id=None, reply_handle=None):
    """Recover a pending head, else derive the one next immutable trigger.

    Coordinator supplies one sufficiently recent committed poll per connection;
    all newly joined/reassigned scopes may use that same receipt. An absent poll
    returns no enrollment work. Subsequent updates do not need another poll ID.
    """
    from ._evaluation_projections import _observation_plan
    with database(store) as db:
        db.execute("BEGIN")
        base, measurement, declaration, _ = _base(db, actor_run_id, measurement_id, decision, reply_handle, "record")
        rows = _rows(db, base)
        for _, plan in rows:
            if not _settled(db, plan["cause"]):
                return plan
        if reply_handle is not None and not rows:
            return _observation_plan(db, actor_run_id, measurement_id, decision, reply_handle, sender_ids)
        enrollment = _enrollment_kind(db, measurement, reply_handle)
        if not any(plan["cause"]["trigger"]["kind"] == enrollment for _, plan in rows):
            if poll_journal_id is None:
                return None
            trigger = {"kind": enrollment, "poll_journal_id": poll_journal_id}
        else:
            trigger = _next_source_trigger(db, base, measurement, declaration, _senders(db, measurement, sender_ids), rows)
            if trigger is None:
                return None
        return _continuous_plan(db, actor_run_id, measurement_id, decision, sender_ids, trigger, reply_handle=reply_handle)


def read_continuous_scopes(store, run_id, connection_id):
    """Enumerate current scopes and enrollment needs from durable authority.

    A pending calculation does not request a newer poll. Each initial/catchup
    uses the same per-connection receipt when it first becomes eligible.
    """
    from ._evaluation_projections import _definition
    with database(store) as db:
        db.execute("BEGIN")
        scopes = []
        for assignment in db.execute("""SELECT a.* FROM evaluation_control_assignments a
            JOIN evaluation_measurements m USING(measurement_id)
            JOIN evaluation_actors p ON p.run_id=a.actor_run_id
            WHERE m.evaluation_run_id=? AND m.connection_id=? AND m.status='running'
            AND p.role='candidate' AND p.managed=0 AND a.active=1 AND a.pending_journal_id IS NULL
            ORDER BY m.measurement_id,a.actor_run_id""", (run_id, connection_id)):
            actor, measurement_id = assignment["actor_run_id"], assignment["measurement_id"]
            for decision in sorted(json.loads(assignment["granted_scope_json"])["decisions"]):
                _, _, _, definition, _ = _definition(db, actor, measurement_id, decision)
                if definition["observe"].get("delivery", "on_request") != "continuous":
                    continue
                handles = [row[0] for row in db.execute("""SELECT handle FROM evaluation_reply_handles
                    WHERE actor_run_id=? AND measurement_id=? AND decision=?
                    AND revoked_at IS NULL AND assignment_revision=? ORDER BY issued_at,handle""",
                    (actor, measurement_id, decision, assignment["revision"]))]
                if definition["call_mode"] in ("proactive", "both"):
                    handles.insert(0, None)
                for handle in handles:
                    base, measurement, _, operation = _base(db, actor, measurement_id, decision, handle, "record")
                    if not current_observation_authority(db, {**base, "notice": {"operation": operation}}):
                        continue
                    rows = _rows(db, base)
                    enrollment = _enrollment_kind(db, measurement, handle)
                    needs_poll = (enrollment != "request" and (handle is None or bool(rows))
                        and not any(plan["cause"]["trigger"]["kind"] == enrollment for _, plan in rows)
                        and all(_settled(db, plan["cause"]) for _, plan in rows))
                    minimum = _join(db, actor, measurement_id)["first_recorded_at"]
                    if handle is not None:
                        minimum = max(minimum, db.execute("SELECT issued_at FROM evaluation_reply_handles WHERE handle=?", (handle,)).fetchone()[0])
                    scopes.append({"actor_run_id": actor, "measurement_id": measurement_id,
                        "decision": decision, "reply_handle": handle,
                        "needs_poll": needs_poll, "minimum_poll_at": minimum})
        return scopes


def current_continuous_poll(store, run_id, connection_id, minimum):
    """Recover a sufficiently late committed receipt; never manufacture a cut."""
    from ._evaluation_requests import _read_request
    with database(store) as db:
        db.execute("BEGIN")
        connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=? AND evaluation_run_id=?", (connection_id, run_id)).fetchone()
        if connection is None:
            raise ValueError("Continuous poll belongs to another Evaluation.")
        current = json.loads(db.execute("SELECT boundary_json FROM evaluation_systems WHERE system_id=?", (connection["system_id"],)).fetchone()[0])
        if current["wall_time"] < minimum:
            return None
        for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=?
            AND connection_id=? AND environment_version=? AND channel='adapter' AND method='poll'
            AND json_type(progress_json,'$.record_ingestion') IS NOT NULL
            ORDER BY accepted_at DESC,journal_id""", (run_id, connection_id, connection["environment_version"])):
            journal = _read_request(db, row[0])
            if (journal["terminal"] is not None and journal["terminal"]["outcome"] == "ok"
                    and journal["progress"]["record_ingestion"]["ingestion_boundary"] == current):
                return row[0]
        return None
