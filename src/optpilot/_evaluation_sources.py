"""Select declared FunctionRef inputs from fixed definitions and recorded evidence.

These functions are trusted executor helpers, not a participant data API. The
executor must supply the authorized sender identities explicitly. No lookup
implicitly grants every stream in a shared system. Selection runs in the same
database snapshot as score admission, or returns a detached initial input for
the computation ledger to freeze before execution.
"""

from __future__ import annotations

import json
import re

from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _boundary, _record_view, _shape, _stream_visible
from ._evaluation_store import fixed_definition, json_copy, read_json
from ._experiment_store import database, encode


def _pointer(value, pointer):
    if pointer == "":
        return True, value
    if not isinstance(pointer, str) or not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise ValueError("Source pointer must be an RFC 6901 JSON Pointer.")
    for escaped in pointer[1:].split("/"):
        token = escaped.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", token) and len(token) < 20 and int(token) < len(value):
            value = value[int(token)]
        else:
            return False, None
    return True, value


def _context(db, measurement, context, slot, *, historical=False, request_boundary=None):
    projection = slot in ("observe", "response")
    scheduled = slot in ("reward", "stop", "condition")
    _shape(context, ("measurement_id", "measurement_start", "measurement_end", "read_at", "interval"),
           ("decision",) if projection or slot == "reward" else (), label="FunctionContext")
    if (projection or slot == "reward") and not isinstance(context.get("decision"), str):
        raise ValueError("This slot requires its exact decision name.")
    if context["measurement_id"] != measurement["measurement_id"]:
        raise ValueError("Source context belongs to a different measurement.")
    start = None if measurement["start_json"] is None else json.loads(measurement["start_json"])
    end = None if measurement["end_json"] is None else json.loads(measurement["end_json"])
    prestart = slot in ("initial_check", "background_context")
    expected_start, expected_end = (None, None) if prestart else (start, end if slot in ("score", "response") else None)
    if historical and slot == "response" and context["measurement_end"] is None:
        expected_end = None
    if slot in ("reward", "condition") and context["measurement_end"] is not None:
        expected_end = end
    if context["measurement_start"] != expected_start or context["measurement_end"] != expected_end:
        raise ValueError("Source context must use the measurement's saved boundaries.")
    read_at = context["read_at"]
    _boundary(read_at)
    system = db.execute("SELECT last_position FROM evaluation_systems WHERE system_id=?", (measurement["system_id"],)).fetchone()
    old_request = slot == "observe" and request_boundary is not None and encode(read_at) == encode(request_boundary)
    if read_at["position"] > system["last_position"] or (read_at["wall_time"] < measurement["created_at"] and not old_request):
        raise ValueError("Source read_at is outside the known measurement history.")
    _shape(context["interval"], ("start", "end"), label="FunctionContext.interval")
    expected_interval = {"start": start, "end": end} if slot == "score" else {"start": read_at, "end": read_at}
    if scheduled:
        interval_start = context["interval"]["start"]
        _boundary(interval_start)
        if (start is None or context["interval"]["end"] != read_at
                or interval_start["position"] < start["position"] or interval_start["wall_time"] < start["wall_time"]
                or interval_start["position"] > read_at["position"] or interval_start["wall_time"] > read_at["wall_time"]
                or (context["measurement_end"] is not None and context["measurement_end"] != read_at)):
            raise ValueError("Schedule interval must run from its previous cut to its current read_at.")
    elif context["interval"] != expected_interval:
        raise ValueError("Source interval does not match the selected function slot.")
    if slot == "context" and (start is None or read_at != start):
        raise ValueError("Task.context reads exactly its saved measurement start.")
    if slot == "initial_check" and start is not None and not historical:
        raise ValueError("Initial checks must be prepared before measurement start.")
    if slot == "background_context" and measurement["status"] != "preparing" and not historical:
        raise ValueError("Background context must be prepared before the measurement starts.")
    if prestart and start is not None and (
        read_at["position"] > start["position"] or read_at["wall_time"] > start["wall_time"]
    ):
        raise ValueError("Initial check read_at cannot follow the saved measurement start.")
    if slot == "score" and (start is None or end is None or read_at["position"] < end["position"] or read_at["wall_time"] < end["wall_time"]):
        raise ValueError("Score sources require sealed boundaries preceding read_at.")
    if projection and start is None:
        raise ValueError("Decision projections require an opened measurement interval.")


def _senders(db, measurement, sender_ids):
    if not isinstance(sender_ids, (list, tuple)) or any(not isinstance(x, str) or not x for x in sender_ids) or len(set(sender_ids)) != len(sender_ids):
        raise ValueError("Authorized sender_ids must be an explicit list of distinct identities.")
    streams = {}
    for sender in sender_ids:
        stream = db.execute("SELECT * FROM evaluation_message_streams WHERE sender_id=?", (sender,)).fetchone()
        if stream is None or not _stream_visible(db, measurement, stream):
            raise ValueError("Authorized sender must belong to this measurement's Environment and system.")
        streams[sender] = dict(stream)
    return streams


def _bounds(source, context, slot):
    if source["window"] == "interval":
        if slot in ("reward", "stop"):
            return context["interval"]["start"], context["interval"]["end"]
        raise ValueError("Scheduled interval Sources are not implemented in the initial batch runtime.")
    if source["window"] == "system":
        return None, context["read_at"]
    start = context["measurement_start"]
    if start is None:
        raise ValueError("measurement Sources require an opened measurement interval.")
    return start, context["measurement_end"] if slot == "score" else context["read_at"]


def _gaps(db, measurement, source, streams, lower, upper):
    """Use confirmed ingestion cuts; never invent positions for missing messages.

    A gap discovered before a new measurement does not invalidate that later
    window. Empty gapped polls still have an ingestion clock, so a gap at the
    same position can fall inside a nonempty time window. System history retains
    every earlier gap. The reported producer clock is not a local read boundary.
    """
    gaps = []
    for issue in db.execute("SELECT * FROM evaluation_evidence_issues WHERE system_id=? AND kind='poll_gap' ORDER BY rowid", (measurement["system_id"],)):
        evidence = read_json(db, issue["evidence_blob"])
        connection = db.execute("SELECT environment_version FROM evaluation_connections WHERE connection_id=?", (evidence["connection_id"],)).fetchone()
        if connection is None or connection["environment_version"] != measurement["environment_version"]:
            continue
        cut = evidence["ingestion_boundary"]
        if cut["position"] > upper["position"] or cut["wall_time"] > upper["wall_time"]:
            continue
        if lower is not None and cut["position"] <= lower["position"] and cut["wall_time"] <= lower["wall_time"]:
            continue
        if source["kind"] == "events" and source["name"] not in evidence["events"]:
            continue
        # A connection may collect a stream registered by another connection.
        # The current poll contract does not identify every lost sender, so
        # registration_connection_id cannot prove a selected stream unaffected.
        # Conservatively invalidate this Environment's matching collection.
        if streams:
            gaps.append(issue["issue_id"])
    return gaps


def _call_identity(db, measurement, call_id, upper, streams):
    row = db.execute("""SELECT c.operation,c.measurement_id,n.connection_id,n.environment_version,n.system_id
        FROM evaluation_calls c JOIN evaluation_measurements m USING(measurement_id)
        JOIN evaluation_connections n USING(connection_id) WHERE c.call_id=? AND c.created_at<=?""", (call_id, upper["wall_time"])).fetchone()
    if (row is not None and row["system_id"] == measurement["system_id"]
            and row["environment_version"] == measurement["environment_version"]):
        return row["operation"], row["measurement_id"]
    rows = db.execute("""SELECT r.envelope_blob,r.sender_id FROM evaluation_message_records r
        JOIN evaluation_message_streams s USING(sender_id)
        WHERE r.system_id=? AND s.environment_version=? AND r.call_id=? AND r.payload_type='call'
        AND r.position<=? AND r.wall_time<=? ORDER BY r.position""",
        (measurement["system_id"], measurement["environment_version"], call_id, upper["position"], upper["wall_time"]))
    row = next((row for row in rows if row["sender_id"] in streams), None)
    return (None, None) if row is None else (read_json(db, row["envelope_blob"])["payload"]["operation"], None)


def _records(db, measurement, source, streams, context, slot):
    lower, upper = _bounds(source, context, slot)
    if not streams:
        return [], [], "No authorized collection streams were supplied."
    if lower is not None and (lower["position"] > upper["position"] or (source["window"] == "interval" and lower == upper)):
        # A newly assigned recipient still reads the original request cut.
        # Its own measurement can begin later, leaving this window empty.
        return [], [], None
    gaps = _gaps(db, measurement, source, streams, lower, upper)
    rows = db.execute("""SELECT r.* FROM evaluation_message_records r
        WHERE r.system_id=? AND r.position>? AND r.position<=?
        AND r.wall_time<=? ORDER BY r.position""",
        (measurement["system_id"], 0 if lower is None else lower["position"], upper["position"], upper["wall_time"]))
    selected, unresolved = [], False
    for row in rows:
        if row["sender_id"] not in streams:
            continue
        record = _record_view(db, row)
        body = record["payload"]
        if source["kind"] == "events":
            if body["type"] == "event" and body["event"] == source["name"]:
                selected.append(record)
        elif body["type"] in ("call", "call_status", "call_progress", "call_result"):
            operation, owner = _call_identity(db, measurement, row["call_id"], upper, streams)
            if source.get("origin", "measurement") == "measurement" and owner != measurement["measurement_id"]:
                continue
            if operation is None:
                unresolved = True
            elif operation == source["name"]:
                selected.append(record)
    if gaps:
        return selected, gaps, "Confirmed record gaps: " + ", ".join(gaps)
    if unresolved:
        return selected, [], "A call update has no known operation at this read boundary."
    return selected, [], None


def _source_declaration(db, measurement, owner, pointer):
    """Recognize authored source slots, never similarly named business values."""
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    if owner == instance["task"] and pointer in ("/spec/context/project", "/spec/score/compute"):
        slot = "context" if pointer == "/spec/context/project" else "score"
        return slot, task[slot]
    if owner == instance["task"]:
        for slot in ("reward", "stop"):
            if slot in task and pointer == f"/spec/{slot}/compute":
                return slot, task[slot]
        for name, decision in task["decisions"].items():
            escaped = name.replace("~", "~0").replace("/", "~1")
            for slot in ("observe", "response"):
                if slot in decision and pointer == f"/spec/decisions/{escaped}/{slot}/project":
                    return slot, decision[slot]
    for index, check in enumerate(instance["background"]["checks"]):
        if owner == measurement["task_instance_version"] and pointer == f"/spec/background/checks/{index}/compute":
            return "initial_check", check
    if owner == measurement["task_instance_version"]:
        for name, program in instance["background"]["programs"].items():
            prefix = "/spec/background/programs/" + name.replace("~", "~0").replace("/", "~1")
            if pointer == prefix + "/context/project":
                return "background_context", program["context"]
    raise ValueError("Source function is not this measurement's declared source function.")


def _request_assigned(db, measurement, record_id):
    return db.execute("""SELECT 1 FROM evaluation_reply_handles h
        JOIN evaluation_system_requests r USING (system_id,request_id)
        WHERE h.measurement_id=? AND r.original_record_id=? LIMIT 1""",
        (measurement["measurement_id"], record_id)).fetchone() is not None


def _request_source(db, measurement, record_id, streams):
    """Read one verified raw system request, including a legitimate null data."""
    row = db.execute("""SELECT r.*,s.environment_version FROM evaluation_message_records r
        JOIN evaluation_message_streams s USING(sender_id) WHERE record_id=?""", (record_id,)).fetchone()
    if (row is None or row["payload_type"] != "operation_requested" or row["sender_id"] not in streams
            or not _stream_visible(db, measurement, row)):
        raise ValueError("Observation request must be an original authorized Environment/system record.")
    record = _record_view(db, row)
    interface = fixed_definition(db, fixed_definition(db, measurement["environment_version"], "Environment")["spec"]["environment_interface"],
                                 "EnvironmentInterface")["spec"]
    body = record["payload"]
    operation = interface["operations"].get(body["operation"])
    from ._evaluation_records import _value_issues

    if (operation is None or operation["call_mode"] not in ("on_request", "both")
            or _value_issues(body["data"], operation.get("request_data_schema", {"type": "null"}), "request.data")):
        raise ValueError("Original request does not satisfy its fixed Environment Interface.")
    boundary = {key: record[key] for key in ("position", "wall_time", "system_time")}
    return record, boundary


def _selected_source_records(db, measurement, context, declarations, sources, *, slot):
    """Validate exact selected MessageRecords and return their original IDs.

    The trusted selector owns authorization/completeness. This checks persisted
    identity and the declared window; parameter values are arbitrary business
    JSON and are never scanned for record-like dictionaries.
    """
    if not isinstance(sources, dict) or set(sources) != set(declarations):
        raise ValueError("Source aliases must exactly match the fixed Sources declaration.")
    selected = []
    for alias, result in sources.items():
        _shape(result, ("available",), ("value",), "SourceResult")
        if type(result["available"]) is not bool or ("value" in result) != result["available"]:
            raise ValueError("SourceResult has value exactly when available is true.")
        source = declarations[alias]
        if result["available"] and source["kind"] == "parameters":
            instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
            exists, expected = _pointer(instance["parameters"], source.get("pointer", ""))
            if not exists or encode(result["value"]) != encode(expected):
                raise ValueError("Parameter Source differs from the selected fixed Task Instance parameters.")
        if not result["available"] or source["kind"] not in ("events", "calls"):
            continue
        values = result["value"] if source["take"] == "history" else [result["value"]]
        if not isinstance(values, list):
            raise ValueError("A history Source must contain a list of original MessageRecords.")
        lower, upper = _bounds(source, context, slot)
        previous = -1
        for value in values:
            if not isinstance(value, dict) or not isinstance(value.get("record_id"), str):
                raise ValueError("A record Source must contain original MessageRecords.")
            row = db.execute("""SELECT r.*,s.environment_version FROM evaluation_message_records r
                JOIN evaluation_message_streams s USING(sender_id) WHERE r.record_id=?""", (value["record_id"],)).fetchone()
            if (row is None or not _stream_visible(db, measurement, row)
                    or row["position"] > upper["position"] or row["wall_time"] > upper["wall_time"]
                    or row["position"] > context["read_at"]["position"]
                    or row["wall_time"] > context["read_at"]["wall_time"]
                    or (lower is not None and row["position"] <= lower["position"])):
                raise ValueError("Source evidence record is outside its sample's Environment/system/read_at/window.")
            if encode(_record_view(db, row)) != encode(value):
                raise ValueError("Selected MessageRecord differs from the original stored record.")
            if row["position"] <= previous:
                raise ValueError("A history Source must contain distinct records in system position order.")
            previous = row["position"]
            body = value["payload"]
            if source["kind"] == "events":
                if body["type"] != "event" or body["event"] != source["name"]:
                    raise ValueError("Selected record does not match its declared event Source.")
            else:
                if body["type"] not in ("call", "call_status", "call_progress", "call_result"):
                    raise ValueError("Selected record does not match its declared call Source.")
                # Authorization was already applied by the trusted selector;
                # this lookup verifies classification, not an access grant.
                streams = {item["sender_id"] for item in db.execute("SELECT * FROM evaluation_message_streams WHERE system_id=?",
                           (measurement["system_id"],)) if _stream_visible(db, measurement, item)}
                operation, owner = _call_identity(db, measurement, row["call_id"], upper, streams)
                if operation != source["name"] or (source.get("origin", "measurement") == "measurement" and owner != measurement["measurement_id"]):
                    raise ValueError("Selected record does not match its declared operation/measurement Source.")
            selected.append(row["record_id"])
    return list(dict.fromkeys(selected))


def _source_evidence(sources, declarations, evidence, selected):
    _shape(evidence, ("record_ids", "gaps", "errors"), ("resources",), "source evidence")
    for name in ("record_ids", "gaps"):
        values = evidence[name]
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values) or len(set(values)) != len(values):
            raise ValueError(f"Source evidence {name} must contain distinct strings.")
    if set(evidence["record_ids"]) != set(selected):
        raise ValueError("Source evidence record_ids must identify exactly the selected original records.")
    if not isinstance(evidence["errors"], dict) or any(
        alias not in sources or not isinstance(error, str) for alias, error in evidence["errors"].items()
    ):
        raise ValueError("Source evidence errors must map declared aliases to strings.")
    for alias in evidence["gaps"]:
        if alias not in sources or sources[alias]["available"] or declarations[alias]["kind"] not in ("events", "calls"):
            raise ValueError("A record gap must identify an unavailable declared source.")
    return [alias for alias, source in declarations.items()
            if source.get("missing", "error") == "error" and not sources[alias]["available"]]


def _attach_record_ids(db, measurement_id, selected):
    """Caller freezes the corresponding input/failure in this same transaction."""
    existing = json.loads(_get_measurement(db, measurement_id)["record_ids_json"])
    merged = set(existing) | set(selected)
    if merged != set(existing):
        ordered = sorted(merged, key=lambda identity: db.execute(
            "SELECT position FROM evaluation_message_records WHERE record_id=?", (identity,)).fetchone()[0])
        db.execute("UPDATE evaluation_measurements SET record_ids_json=? WHERE measurement_id=?", (encode(ordered), measurement_id))


def _source_input_records(db, measurement_id, owner, pointer, value, *, historical=False):
    measurement = _get_measurement(db, measurement_id)
    slot, declaration = _source_declaration(db, measurement, owner, pointer)
    _shape(value, ("sources", "context"), label="FunctionInput")
    _context(db, measurement, value["context"], slot, historical=historical)
    selected = _selected_source_records(db, measurement, value["context"], declaration["sources"], value["sources"], slot=slot)
    return measurement, slot, declaration, selected


def _attach_source_snapshot(db, measurement_id, snapshot):
    """Attach evidence when the caller freezes a source-selection failure.

    This performs no independent commit or read-only preview mutation. The
    caller must save the full snapshot as its failure evidence in the same
    transaction. Unavailable Sources contribute no undelivered record values.
    """
    snapshot = json_copy(snapshot)
    _shape(snapshot, ("owner_version", "function_pointer", "input", "evidence", "missing_error"), label="source snapshot")
    _, _, declaration, selected = _source_input_records(db, measurement_id, snapshot["owner_version"],
                                                       snapshot["function_pointer"], snapshot["input"])
    missing = _source_evidence(snapshot["input"]["sources"], declaration["sources"], snapshot["evidence"], selected)
    if snapshot["missing_error"] != missing:
        raise ValueError("Source snapshot missing_error differs from its declared Sources.")
    _attach_record_ids(db, measurement_id, selected)
    return selected


def resolve_function_sources(db, measurement_id, *, slot, context, sender_ids, condition_index=None,
                             decision=None, request_record_id=None, feedback=None, background_program=None):
    """Resolve a fixed source declaration for a trusted executor.

    Caller owns the database snapshot. Unknown slots are rejected; this helper
    does not accept authored replacements for Sources or implicit file grants.
    Request records are verified original authorized envelopes. A response's
    feedback is supplied by the projection ledger after verifying its immutable
    call trigger; this read-only helper does not authorize Candidate delivery.
    """
    if slot not in ("context", "initial_check", "background_context", "score", "observe", "response", "reward", "stop", "condition"):
        raise ValueError("Unsupported initial runtime function source slot.")
    if background_program is not None and slot != "background_context":
        raise ValueError("background_program applies only to a BackgroundProgram context.")
    measurement = _get_measurement(db, measurement_id)
    context = json_copy(context)
    streams = _senders(db, measurement, sender_ids)
    scheduled = slot in ("reward", "stop", "condition")
    request, request_boundary = None, None
    if request_record_id is not None:
        if slot != "observe" and not scheduled:
            raise ValueError("Only observations and request-triggered calculations can select an original system request.")
        request, request_boundary = _request_source(db, measurement, request_record_id, streams)
        if scheduled and (request_boundary != context.get("read_at") or not _request_assigned(db, measurement, request_record_id)):
            raise ValueError("A scheduled request Source requires its assigned request at the exact trigger boundary.")
    if feedback is not None and slot != "response":
        raise ValueError("Feedback Sources are restricted to response projections.")
    _context(db, measurement, context, slot, historical=slot == "response", request_boundary=request_boundary)
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    if slot == "background_context":
        programs = instance["background"]["programs"]
        if (not isinstance(background_program, str) or background_program not in programs
                or condition_index is not None or decision is not None):
            raise ValueError("Background context requires the exact declared program.")
        path = background_program.replace("~", "~0").replace("/", "~1")
        owner = measurement["task_instance_version"]
        pointer = "/spec/background/programs/" + path + "/context/project"
        declaration = programs[background_program]["context"]
    elif slot in ("initial_check", "condition"):
        checks = instance["background"]["checks"]
        if type(condition_index) is not int or not 0 <= condition_index < len(checks):
            raise ValueError("ConditionCheck requires a declared condition_index.")
        declaration = checks[condition_index]
        if slot == "condition" and "schedule" not in declaration:
            raise ValueError("Scheduled ConditionCheck requires its declared schedule.")
        owner, pointer = measurement["task_instance_version"], f"/spec/background/checks/{condition_index}/compute"
    elif slot in ("observe", "response"):
        if condition_index is not None or not isinstance(decision, str) or decision not in task["decisions"]:
            raise ValueError("Decision projection requires an exact declared decision.")
        if context["decision"] != decision:
            raise ValueError("FunctionContext decision differs from its projection declaration.")
        definition = task["decisions"][decision]
        if slot not in definition:
            raise ValueError("This decision does not declare a response projection.")
        if request is not None and request["payload"]["operation"] not in definition["operations"]:
            raise ValueError("Request operation is outside the selected decision.")
        owner = instance["task"]
        pointer = "/spec/decisions/" + decision.replace("~", "~0").replace("/", "~1") + "/" + slot + "/project"
        declaration = definition[slot]
    elif slot in ("reward", "stop"):
        if condition_index is not None or slot not in task:
            raise ValueError("Schedule must name a declared Task function.")
        declaration = task[slot]
        if slot == "reward" and (decision not in declaration["recipients"] or decision != context.get("decision")):
            raise ValueError("Reward requires the exact declared recipient decision.")
        if slot == "stop" and decision is not None:
            raise ValueError("Stop applies to a whole measurement.")
        owner, pointer = instance["task"], f"/spec/{slot}/compute"
    else:
        if condition_index is not None:
            raise ValueError("condition_index only applies to ConditionChecks.")
        if decision is not None:
            raise ValueError("decision only applies to a decision projection.")
        owner, pointer, declaration = instance["task"], "/spec/" + slot + ("/project" if slot == "context" else "/compute"), task[slot]
    sources, evidence = {}, {"record_ids": [], "gaps": [], "errors": {}}
    for alias, source in declaration["sources"].items():
        if source["kind"] == "parameters":
            available, value = _pointer(instance["parameters"], source.get("pointer", ""))
            if not available:
                evidence["errors"][alias] = "Task Instance parameters do not contain the selected pointer."
        elif source["kind"] in ("request", "feedback"):
            present = request is not None if source["kind"] == "request" else feedback is not None
            raw = request["payload"]["data"] if source["kind"] == "request" and request is not None else feedback
            available, value = _pointer(raw, source.get("pointer", "")) if present else (False, None)
            if not available:
                evidence["errors"][alias] = "The current " + source["kind"] + " does not contain the selected value."
            elif scheduled and source["kind"] == "request":
                evidence["record_ids"].append(request_record_id)
        elif source["kind"] in ("events", "calls"):
            records, gaps, error = _records(db, measurement, source, streams, context, slot)
            if gaps:
                evidence["gaps"].append(alias)
            available = error is None and (source["take"] == "history" or bool(records))
            value = records if source["take"] == "history" else records[-1] if records else None
            if available:
                evidence["record_ids"].extend(record["record_id"] for record in (records if source["take"] == "history" else [value]))
            if not available:
                evidence["errors"][alias] = error or "No matching record exists at this read boundary."
        else:
            raise ValueError("Request/feedback Sources require their later interactive runtime context.")
        sources[alias] = {"available": available, **({"value": value} if available else {})}
    evidence["record_ids"] = list(dict.fromkeys(evidence["record_ids"]))
    missing = [alias for alias, source in declaration["sources"].items()
               if source.get("missing", "error") == "error" and not sources[alias]["available"]]
    return {"owner_version": owner, "function_pointer": pointer, "input": {"sources": sources, "context": context},
            "evidence": evidence, "missing_error": missing}


def read_function_sources(store, measurement_id, *, slot, context, sender_ids, condition_index=None,
                          decision=None, request_record_id=None, feedback=None, background_program=None):
    with database(store) as db:
        db.execute("BEGIN")
        return resolve_function_sources(db, measurement_id, slot=slot, context=context,
                                        sender_ids=sender_ids, condition_index=condition_index, decision=decision,
                                        request_record_id=request_record_id, feedback=feedback,
                                        background_program=background_program)


def score_source_resolver(*, senders_by_measurement):
    """Return an admit_score callback with a detached explicit authorization map."""
    bindings = json_copy(senders_by_measurement)
    if not isinstance(bindings, dict):
        raise ValueError("senders_by_measurement must map measurement IDs to sender lists.")

    def resolve(db, measurement, context):
        identity = measurement["measurement_id"]
        if identity not in bindings:
            raise ValueError("Score measurement has no explicit source authorization.")
        snapshot = resolve_function_sources(db, identity, slot="score", context=context, sender_ids=bindings[identity])
        if encode(snapshot["input"]["context"]) != encode(context):
            raise ValueError("Score source resolution changed the fixed read context.")
        return {"sources": snapshot["input"]["sources"], "evidence": snapshot["evidence"]}

    return resolve
