"""Reconcile saved call evidence without dispatching or repeating effects.

Method replies remain in their request journal. Call snapshots independently
retain confirmed status, acquired results and unresolved physical effects.
Record positions order stream evidence. A subsequent query establishes causal
freshness only when accepted after the prior observation was committed; query
acceptance times alone do not order overlapping snapshots or the two channels.
"""

from __future__ import annotations

import json

from ._content_identity import request_digest
from ._evaluation_records import _guard, _shape, _snapshot, _value_issues, validate_message_envelope
from ._evaluation_requests import _read_request
from ._evaluation_store import finite_time, fixed_definition, json_copy, read_json, record_issue, text
from ._experiment_store import database, encode, transaction


_TERMINAL = ("succeeded", "rejected", "failed", "cancelled")
_RANK = {"submitted": 0, "accepted": 1, "running": 2}
_RECEIPT = "call_reconciliation"

# Match the partial index used by feedback. The protected receipt is written
# only after _request_target verifies the original Adapter connection and method.
_METHOD_RECEIPT_FILTER = """channel='adapter' AND connection_id=?
    AND method IN ('submit_call','inspect_call','cancel_call')
    AND json_extract(progress_json,'$.call_reconciliation.call_id')=?"""
_METHOD_OBSERVATIONS_SQL = f"""SELECT journal_id,accepted_at,progress_json FROM evaluation_requests
    WHERE {_METHOD_RECEIPT_FILTER} ORDER BY rowid"""
_LATEST_METHOD_ACCEPTANCE_SQL = f"""SELECT MAX(accepted_at) FROM evaluation_requests
    WHERE {_METHOD_RECEIPT_FILTER}"""


def _observation_boundary(db, call, timestamp):
    system = db.execute("SELECT last_position,boundary_json FROM evaluation_systems WHERE system_id=?",
                        (call["system_id"],)).fetchone()
    if timestamp < json.loads(system["boundary_json"])["wall_time"]:
        raise ValueError("Call observation cannot precede the known coordinator boundary.")
    return {"position": system["last_position"], "wall_time": timestamp, "system_time": None}


def _get(db, call_id):
    from ._evaluation_calls import _get_call, _intent

    call = _get_call(db, call_id)
    if _intent(db, call_id) is None:
        raise ValueError("Physical call evidence requires an original prepared Adapter intent.")
    return call


def _view(db, call_id):
    from ._evaluation_calls import _call_view

    return _call_view(db, _get(db, call_id))


def _interface(db, call):
    environment = fixed_definition(db, call["environment_version"], "Environment")["spec"]
    return fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]


def _issue(db, call, evidence, reason, *, kind="call_protocol_error"):
    return record_issue(db, kind, {"call_id": call["call_id"], "reason": reason, **evidence},
                        evaluation_run_id=call["evaluation_run_id"], system_id=call["system_id"])


def _protocol_error(reason, issue_id):
    return {"code": "protocol_error", "message": reason, "details": {"issue_id": issue_id}}


def _merge(db, call, incoming, evidence, *, fresh, preserve_uncertainty=(), method_observation=False):
    """Merge confirmed facts; preserve conflicts separately from the original."""
    old = json.loads(call["state_json"])
    incoming = json_copy(incoming)
    try:
        _snapshot(incoming)
    except ValueError as error:
        return old, [_issue(db, call, evidence, "Malformed CallSnapshot: " + str(error))]
    if incoming["call_id"] != call["call_id"]:
        return old, [_issue(db, call, evidence, "Call snapshot targets a different call.", kind="call_identity_conflict")]
    issues = []
    if old["status"] in _TERMINAL and incoming["status"] in _TERMINAL and incoming["status"] != old["status"]:
        issues.append(_issue(db, call, evidence, "Observed terminal call status conflicts with the retained terminal fact.",
                             kind="call_identity_conflict"))
        return old, issues
    if old["result_status"] == "available" and incoming["status"] in ("rejected", "failed", "cancelled"):
        issues.append(_issue(db, call, evidence, "Non-success terminal status contradicts an already acquired successful result.",
                             kind="call_identity_conflict"))
        return old, issues
    regresses = (old["status"] in _TERMINAL and incoming["status"] not in _TERMINAL) or (
        old["status"] in _RANK and incoming["status"] in _RANK and _RANK[incoming["status"]] < _RANK[old["status"]])
    if regresses and incoming["result_status"] != "available" and not method_observation:
        return old, issues
    if regresses and incoming["result_status"] == "available" and old["status"] in ("rejected", "failed", "cancelled"):
        issues.append(_issue(db, call, evidence, "Acquired successful result contradicts the retained non-success terminal status.",
                             kind="call_identity_conflict"))
        return old, issues
    # An older execution-status snapshot can supply a result acquired only now.
    # Keep the newer status/uncertainty while validating that independent fact.
    result = dict(old) if regresses else dict(incoming)
    if regresses and incoming["result_status"] == "available":
        result.update(result_status="available", result=incoming["result"])
    retained_uncertainty = set(old["uncertain_about"]) & set(preserve_uncertainty)
    if method_observation or (fresh and not regresses):
        # Acceptance order does not age an overlapping method's newly observed
        # uncertainty. Causal barriers govern what it can clear independently
        # from monotonic status and acquired-result handling below.
        if regresses:
            retained_uncertainty.update(old["uncertain_about"])
        result["uncertain_about"] = list(dict.fromkeys([
            *incoming["uncertain_about"],
            *(part for part in old["uncertain_about"] if part in retained_uncertainty),
        ]))
        result["uncertainty"] = bool(result["uncertain_about"])
    else:
        result["uncertainty"] = old["uncertainty"]
        result["uncertain_about"] = old["uncertain_about"]
    if not fresh:
        if result["result_status"] != "available":
            result["result_status"] = old["result_status"]
            if "result" in old:
                result["result"] = old["result"]
            if "error" in old:
                result["error"] = old["error"]
    if incoming["result_status"] == "available":
        operation = _interface(db, call)["operations"].get(call["operation"])
        invalid = operation is None or bool(_value_issues(incoming["result"], operation["result_schema"], "call result"))
        if invalid:
            reason = "Call result does not conform to the fixed operation result_schema."
            issue = _issue(db, call, evidence, reason)
            issues.append(issue)
            result.pop("result", None)
            result.update(result_status="incomplete", error=_protocol_error(reason, issue))
    if old["result_status"] == "available":
        if result["result_status"] == "available" and encode(result["result"]) != encode(old["result"]):
            issues.append(_issue(db, call, evidence, "Observed call result conflicts with the already acquired value.",
                                 kind="call_identity_conflict"))
        result["result_status"] = "available"
        result["result"] = old["result"]
    elif result["result_status"] == "pending" and old["result_status"] in ("incomplete", "unavailable"):
        result["result_status"] = old["result_status"]
        if "error" in old:
            result["error"] = old["error"]
    # Non-success terminal states cannot acquire a successful business result.
    if result["status"] in ("rejected", "failed", "cancelled"):
        result["result_status"] = "unavailable"
        result.pop("result", None)
    _snapshot(result)
    return result, issues


def _method_observations(db, call):
    """Latest meaningful snapshot per journal; arrival order only orders itself."""
    observations = []
    for row in db.execute(_METHOD_OBSERVATIONS_SQL, (call["connection_id"], call["call_id"])):
        for observation in reversed(json.loads(row["progress_json"])[_RECEIPT]["observations"]):
            if "uncertain_about" in observation:
                observations.append((row["journal_id"], row["accepted_at"], observation["applied_at"], observation["uncertain_about"]))
                break
    return observations


def _method_uncertainty(db, call):
    """Unresolved query evidence, excluding only causally superseded snapshots."""
    observations = _method_observations(db, call)
    return list(dict.fromkeys(part for identity, _, applied_at, uncertainty in observations
                              if not any(other != identity and accepted_at > applied_at
                                         for other, accepted_at, _, _ in observations)
                              for part in uncertainty))


def _check_time(call, timestamp, source_time):
    if timestamp < max(call["updated_at"], call["created_at"], source_time):
        raise ValueError("Call reconciliation cannot precede saved call or source evidence.")


def _update(db, call_id, state, timestamp, *, record_ids=None, execution_ids=None):
    if record_ids is None and execution_ids is None:
        db.execute("UPDATE evaluation_calls SET state_json=?,updated_at=? WHERE call_id=?", (encode(state), timestamp, call_id))
    elif record_ids is not None:
        db.execute("UPDATE evaluation_calls SET state_json=?,record_ids_json=?,updated_at=? WHERE call_id=?",
                   (encode(state), encode(record_ids), timestamp, call_id))
    else:
        db.execute("UPDATE evaluation_calls SET execution_ids_json=?,updated_at=? WHERE call_id=?",
                   (encode(execution_ids), timestamp, call_id))


def _request_target(db, call, journal):
    if journal["channel"] != "adapter" or journal["method"] not in ("submit_call", "inspect_call", "cancel_call"):
        raise ValueError("Expected a saved Adapter submit_call, inspect_call or cancel_call request.")
    for name in ("evaluation_run_id", "environment_version", "connection_id"):
        if journal[name] != call[name]:
            raise ValueError("Call method request belongs to a different Evaluation, Environment or connection.")
    params = journal["params"]
    if journal["method"] == "submit_call":
        _shape(params, ("connection_id", "assignment_id", "revision", "message"), label="submit_call params")
        marker = journal["progress"].get("call_submission")
        if not isinstance(marker, dict) or marker.get("call_id") != call["call_id"] or marker.get("adapter_journal_id") != journal["journal_id"]:
            raise ValueError("submit_call requires the protected original call submission binding.")
        message = validate_message_envelope(params["message"])
        body = message["payload"]
        if (params["assignment_id"] != call["assignment_id"] or type(params["revision"]) is not int
                or params["revision"] != call["assignment_revision"] or message["system_id"] != call["system_id"]
                or body["type"] != "call" or body["call_id"] != call["call_id"] or body["operation"] != call["operation"]
                or body.get("request_id") != call["request_id"] or call["arguments_blob"] is None
                or encode(body["arguments"]) != encode(read_json(db, call["arguments_blob"]))):
            raise ValueError("submit_call no longer matches the fixed call intent.")
    else:
        keys = ("connection_id", "call_id") + (("cancel_id",) if journal["method"] == "cancel_call" else ())
        _shape(params, keys, label=journal["method"] + " params")
        if params["call_id"] != call["call_id"]:
            raise ValueError("Method request targets another call.")
        if "cancel_id" in params:
            text(params["cancel_id"], "cancel_id")
    if params["connection_id"] != call["connection_id"]:
        raise ValueError("Method params target another connection.")


def reconcile_call_request(store, call_id, *, adapter_journal_id, coordinator_id, at=None):
    """Apply one saved method observation, preserving its immutable reply.

    A method rejection/failure without a complete CallSnapshot says nothing
    new about physical call termination. cancel_call.accepted only acknowledges
    a cancellation request; the embedded snapshot supplies the actual state.
    """
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        call = _get(db, call_id)
        _guard(db, coordinator_id, call["system_id"])
        journal = _read_request(db, adapter_journal_id)
        _request_target(db, call, journal)
        response = journal["terminal"] if journal["terminal"] is not None else journal["unconfirmed"]
        if response is None:
            raise ValueError("The method has no saved response to reconcile.")
        digest = request_digest(response)
        receipt = journal["progress"].get(_RECEIPT, {"call_id": call_id, "observations": []})
        if receipt["call_id"] != call_id:
            raise ValueError("Method reconciliation receipt belongs to another call.")
        if any(item["response_digest"] == digest for item in receipt["observations"]):
            return _view(db, call_id)
        _check_time(call, timestamp, journal["terminal_at"] or journal["accepted_at"])
        latest = db.execute(_LATEST_METHOD_ACCEPTANCE_SQL, (call["connection_id"], call_id)).fetchone()[0]
        fresh = latest is None or journal["accepted_at"] >= latest
        issues, state = [], json.loads(call["state_json"])
        previous_state = json_copy(state)
        observed_uncertainty = None
        if "value" in response:
            snapshot = response["value"]
            if journal["method"] == "cancel_call":
                try:
                    _shape(snapshot, ("accepted", "snapshot"), label="cancel_call result")
                    if type(snapshot["accepted"]) is not bool:
                        raise ValueError("cancel_call.accepted must be a boolean.")
                    snapshot = snapshot["snapshot"]
                except ValueError as error:
                    issues.append(_issue(db, call, {"adapter_journal_id": adapter_journal_id}, str(error)))
            if not issues:
                raw_boundary = db.execute("""SELECT MAX(wall_time) FROM evaluation_message_records
                    WHERE record_id IN (SELECT value FROM json_each(?)) AND payload_type IN ('call_status','call_result')""",
                    (call["record_ids_json"],)).fetchone()[0]
                barrier = list(state["uncertain_about"]) if raw_boundary is not None and journal["accepted_at"] <= raw_boundary else []
                # In-flight queries can overlap even with unequal acceptance
                # times. Only this same journal's evolving reply or a query
                # accepted after committed evidence can clear its uncertainty.
                barrier.extend(part for identity, _, applied_at, uncertainty in _method_observations(db, call)
                               if identity != adapter_journal_id and journal["accepted_at"] <= applied_at
                               for part in uncertainty)
                state, issues = _merge(db, call, snapshot, {"adapter_journal_id": adapter_journal_id, "response_digest": digest},
                                       fresh=fresh, preserve_uncertainty=barrier, method_observation=True)
                try:
                    _snapshot(snapshot)
                    if snapshot["call_id"] == call_id and (
                        snapshot["status"] == state["status"] or (
                            snapshot["status"] not in _TERMINAL and not (
                                state["status"] in ("rejected", "failed", "cancelled")
                                and snapshot["result_status"] == "available"
                            )
                        )
                    ):
                        observed_uncertainty = snapshot["uncertain_about"]
                except ValueError:
                    pass
        observation = {"response_digest": digest, "response_kind": response["outcome"],
                       "accepted_at": journal["accepted_at"], "applied_at": timestamp, "issue_ids": issues,
                       "snapshot": state, "previous_snapshot": previous_state, "boundary": _observation_boundary(db, call, timestamp),
                       "valid": "value" in response and not issues}
        if observed_uncertainty is not None:
            observation["uncertain_about"] = observed_uncertainty
        receipt["observations"].append(observation)
        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                   (encode({**journal["progress"], _RECEIPT: receipt}), adapter_journal_id))
        _update(db, call_id, state, timestamp)
        return _view(db, call_id)


def _record(db, call, record_id):
    from ._evaluation_records import _stream_visible

    row = db.execute("""SELECT r.*,s.environment_version,s.system_id AS stream_system
        FROM evaluation_message_records r JOIN evaluation_message_streams s USING(sender_id) WHERE record_id=?""",
        (text(record_id, "record_id"),)).fetchone()
    if row is None or row["system_id"] != row["stream_system"] or not _stream_visible(db, call, row):
        raise ValueError("Call evidence must belong to the same registered Environment and system.")
    envelope = validate_message_envelope(read_json(db, row["envelope_blob"]))
    if any(envelope[name] != row[name] for name in ("message_id", "sender_id", "system_id", "sequence")):
        raise ValueError("Record metadata conflicts with its original message.")
    body = envelope["payload"]
    target = body.get("call_id") or body.get("snapshot", {}).get("call_id")
    if target != call["call_id"] or body["type"] not in ("call", "call_status", "call_progress", "call_result", "event"):
        raise ValueError("Record payload is not evidence for this call.")
    return row, body


def reconcile_call_records(store, call_id, record_ids, *, coordinator_id, at=None):
    """Link raw records once in system order and reconcile their actual facts."""
    record_ids = json_copy(record_ids)
    if not isinstance(record_ids, list):
        raise ValueError("record_ids must be an array.")
    for identity in record_ids:
        text(identity, "record_id")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        call = _get(db, call_id)
        _guard(db, coordinator_id, call["system_id"])
        retained = json.loads(call["record_ids_json"])
        known = [_record(db, call, identity) for identity in retained]
        latest = max((row["position"] for row, body in known if body["type"] in ("call_status", "call_result")), default=0)
        incoming = [_record(db, call, identity) for identity in dict.fromkeys(record_ids) if identity not in retained]
        if not incoming:
            return _view(db, call_id)
        _check_time(call, timestamp, max(row["wall_time"] for row, _ in incoming))
        interface = _interface(db, call)
        operation = interface["operations"].get(call["operation"])
        method_uncertainty = _method_uncertainty(db, call)
        from ._evaluation_calls import _intent

        journal = _intent(db, call_id)
        receipts = json_copy(journal["progress"].get("call_record_observations", {"call_id": call_id, "observations": []}))
        if receipts["call_id"] != call_id:
            raise ValueError("Raw call observation receipt belongs to another call.")
        observation_boundary = _observation_boundary(db, call, timestamp)
        for row, body in sorted(incoming, key=lambda item: item[0]["position"]):
            evidence = {"record_id": row["record_id"]}
            state = json.loads(call["state_json"])
            previous_state = json_copy(state)
            issues = []
            if body["type"] == "call_status":
                state, issues = _merge(db, call, body["snapshot"], evidence, fresh=row["position"] >= latest,
                                  preserve_uncertainty=method_uncertainty)
                latest = max(latest, row["position"])
            elif body["type"] == "call_result":
                # Success confirms acceptance/execution; uncertain physical
                # effects are independently retained until explicitly checked.
                uncertain = [part for part in state["uncertain_about"] if part == "effects"]
                snapshot = {"call_id": call_id, "status": "succeeded", "uncertainty": bool(uncertain),
                            "uncertain_about": uncertain, "result_status": "available", "result": body["result"]}
                state, issues = _merge(db, call, snapshot, evidence, fresh=row["position"] >= latest,
                                  preserve_uncertainty=[part for part in method_uncertainty if part == "effects"])
                latest = max(latest, row["position"])
            elif body["type"] == "call":
                if (body["operation"] != call["operation"] or body.get("request_id") != call["request_id"]
                        or call["arguments_blob"] is None or encode(body["arguments"]) != encode(read_json(db, call["arguments_blob"]))):
                    issues.append(_issue(db, call, evidence, "Recorded call message conflicts with fixed submitted arguments.", kind="call_identity_conflict"))
            elif body["type"] == "call_progress":
                if operation is None or _value_issues(body["data"], operation.get("progress_schema", False), "call progress"):
                    issues.append(_issue(db, call, evidence, "Call progress does not conform to the fixed operation progress_schema."))
            elif body["type"] == "event":
                event = interface["events"].get(body["event"])
                if event is None or _value_issues(body["data"], event["schema"], "call event"):
                    issues.append(_issue(db, call, evidence, "Linked event does not conform to the fixed interface schema."))
            receipts["observations"].append({"record_id": row["record_id"], "snapshot": state, "previous_snapshot": previous_state,
                "boundary": observation_boundary, "valid": not issues, "issue_ids": issues})
            _update(db, call_id, state, timestamp)
            call = _get(db, call_id)
        all_records = known + incoming
        ordered = [row["record_id"] for row, _ in sorted(all_records, key=lambda item: item[0]["position"])]
        _update(db, call_id, json.loads(call["state_json"]), timestamp, record_ids=ordered)
        db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                   (encode({**journal["progress"], "call_record_observations": receipts}), journal["journal_id"]))
        return _view(db, call_id)


def link_call_executions(store, call_id, execution_ids, *, coordinator_id, at=None):
    """Retain actual backend execution relationships; never infer completion."""
    from ._evaluation_executions import _read_execution

    execution_ids = json_copy(execution_ids)
    if not isinstance(execution_ids, list):
        raise ValueError("execution_ids must be an array.")
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        call = _get(db, call_id)
        _guard(db, coordinator_id, call["system_id"])
        linked = json.loads(call["execution_ids_json"])
        executions = []
        for identity in execution_ids:
            execution = _read_execution(db, text(identity, "execution_id"))
            if {"kind": "call", "id": call_id} not in execution["links"]:
                raise ValueError("Backend execution must explicitly identify this call.")
            if identity not in linked:
                linked.append(identity)
                executions.append(execution)
        if executions:
            _check_time(call, timestamp, max(item["updated_at"] for item in executions))
            _update(db, call_id, None, timestamp, execution_ids=linked)
        return _view(db, call_id)
