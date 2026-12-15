"""Freeze declared Candidate observations and call feedback before execution.

The canonical internal computation cause fixes recipient, authority revision,
original trigger, input evidence and delivery identity. FunctionInput stays the
article's sources/context object. This trusted ledger does not run a function
or write to a program pipe; FunctionRuntime and the authorized channel do that.
Continuous observations use fixed enrollment and source record boundaries.
"""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._evaluation_computations import _get_computation, _owned_function
from ._evaluation_measurements import _get_measurement
from ._evaluation_records import _record_view, _shape, _snapshot, _value_issues
from ._evaluation_sources import (
    _attach_record_ids, _request_source, _senders, _source_declaration,
    resolve_function_sources,
)
from ._evaluation_store import (
    IdentityConflict, finite_time, fixed_definition, get_actor, get_run, json_copy,
    put_json, read_json, record_issue, text,
)
from ._experiment_store import database, encode, transaction


_FORMAT = "optpilot.projection-cause.v1"
_PURPOSE = {"observation": "decision_observe", "feedback": "decision_response"}
_IDENTITY_FIELDS = ("kind", "actor_run_id", "measurement_id", "decision", "assignment_id", "assignment_revision", "trigger")
_CAUSE_FIELDS = ("format", "identity", *_IDENTITY_FIELDS, "delivery_id", "owner_version", "function_pointer",
                 "input_digest", "evidence", "missing_error", "sender_ids", "notice", "read_at")


def _definition(db, actor_id, measurement_id, decision, *, allow_unowned_rejection=False):
    actor, measurement = get_actor(db, actor_id), _get_measurement(db, measurement_id)
    if actor["role"] == "background":
        if (actor["managed"] or actor["measurement_id"] != measurement_id
                or actor["evaluation_run_id"] != measurement["evaluation_run_id"]):
            raise ValueError("Background feedback requires its measurement's BackgroundProgram actor.")
        instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
        program = instance["background"]["programs"].get(actor["binding"])
        assignment = db.execute("""SELECT * FROM evaluation_control_assignments
            WHERE measurement_id=? AND actor_run_id=? AND source_key=?""",
            (measurement_id, actor_id, "background:" + actor["binding"])).fetchone()
        if program is None or assignment is None or (decision != "background" and not allow_unowned_rejection):
            raise ValueError("Feedback decision is outside the recipient's BackgroundProgram.")
        # This runtime only delivers generic status for background calls.
        return actor, measurement, measurement["task_instance_version"], None, assignment
    if (actor["role"] != "candidate" or actor["managed"] or actor["candidate_run_id"] != measurement["candidate_run_id"]
            or actor["evaluation_run_id"] != measurement["evaluation_run_id"]):
        raise ValueError("Projection recipient must be this measurement's ProgramBinding actor.")
    instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
    task = fixed_definition(db, instance["task"], "Task")["spec"]
    candidate = fixed_definition(db, measurement["candidate_version"], "Candidate")["spec"]
    implementation = next(item for item in candidate["implementations"] if item["task"] == instance["task"])
    binding = implementation["bindings"].get(actor["binding"])
    if binding is None or binding["kind"] != "program":
        raise ValueError("Projection decision is outside the recipient's fixed ProgramBinding.")
    definition = task["decisions"].get(decision) if decision in binding["decisions"] else None
    if definition is None and not allow_unowned_rejection:
        raise ValueError("Projection decision is outside the recipient's fixed ProgramBinding.")
    assignment = db.execute("SELECT * FROM evaluation_control_assignments WHERE measurement_id=? AND actor_run_id=?",
                            (measurement_id, actor_id)).fetchone()
    if assignment is None:
        raise ValueError("Projection requires the recipient's admitted measurement control.")
    return actor, measurement, instance["task"], definition, assignment


def _projection_identity(base):
    content = {name: base[name] for name in _IDENTITY_FIELDS}
    if base["kind"] == "feedback":
        trigger = base["trigger"]
        # Repeated status/results recover the first delivery. Repeated progress
        # values can be separate real events, identified by their original record.
        digest_field = "feedback_digest" if trigger["category"] == "terminal" else "snapshot_digest"
        content["trigger"] = {name: trigger[name] for name in ("call_id", digest_field, "category")}
        if trigger["category"] == "progress":
            content["trigger"]["record_id"] = trigger["record_id"]
    if base["kind"] == "observation" and base["trigger"]["kind"] in ("join", "catchup"):
        content["trigger"] = {key: value for key, value in base["trigger"].items() if key != "poll_journal_id"}
    return request_digest(content)


def _cause(base, source, *, sender_ids, notice, read_at):
    identity = _projection_identity(base)
    return {"format": _FORMAT, "identity": identity, **base, "delivery_id": "projection-message-" + identity,
            "owner_version": source["owner_version"], "function_pointer": source["function_pointer"],
            "input_digest": request_digest(source["input"]), "evidence": source["evidence"],
            "missing_error": source["missing_error"], "sender_ids": list(sender_ids), "notice": notice, "read_at": read_at}


def _decode_cause(value):
    cause = json.loads(value) if isinstance(value, str) else json_copy(value)
    _shape(cause, _CAUSE_FIELDS, label="projection cause")
    if cause["format"] != _FORMAT or cause["kind"] not in _PURPOSE:
        raise ValueError("Unsupported projection cause format or kind.")
    if type(cause["assignment_revision"]) is not int or cause["assignment_revision"] < 0:
        raise ValueError("Projection assignment revision must be a nonnegative integer.")
    if not isinstance(cause["decision"], str):
        raise ValueError("Projection decision must be a string.")
    for name in ("actor_run_id", "measurement_id", "assignment_id", "owner_version"):
        text(cause[name], name)
    trigger = cause["trigger"]
    if not isinstance(trigger, dict):
        raise ValueError("Projection trigger must be a fixed object.")
    if cause["kind"] == "observation":
        if trigger.get("kind") == "request":
            _shape(trigger, ("kind", "reply_handle", "request_revision", "original_record_id"), label="observation trigger")
            if type(trigger["request_revision"]) is not int or trigger["request_revision"] < 0:
                raise ValueError("Initial observation requires an original request assignment.")
        else:
            from ._continuous_observations import validate_continuous_trigger
            validate_continuous_trigger(trigger)
    else:
        fields = {"record": ("record_id",), "method": ("adapter_journal_id", "response_digest"), "local_rejection": (),
                  "local_cancellation": ("candidate_service_journal_id",)}
        if trigger.get("kind") not in fields:
            raise ValueError("Unknown feedback trigger.")
        _shape(trigger, ("kind", "call_id", "snapshot_digest", "feedback_digest", "category", *fields[trigger["kind"]]), label="feedback trigger")
        if trigger["category"] not in ("status", "progress", "terminal"):
            raise ValueError("Unknown feedback category.")
    identity = _projection_identity(cause)
    if cause["identity"] != identity or cause["delivery_id"] != "projection-message-" + identity:
        raise ValueError("Projection identity differs from its immutable cause.")
    return cause


def _find(db, identity):
    return db.execute("""SELECT * FROM evaluation_computations WHERE purpose IN ('decision_observe','decision_response')
        AND json_extract(CASE WHEN json_valid(cause_key) THEN cause_key ELSE '{}' END,'$.format')=?
        AND json_extract(CASE WHEN json_valid(cause_key) THEN cause_key ELSE '{}' END,'$.identity')=?""", (_FORMAT, identity)).fetchone()


def _plan(cause, value):
    return {"cause": cause, "source": {"owner_version": cause["owner_version"], "function_pointer": cause["function_pointer"],
            "input": value, "evidence": cause["evidence"], "missing_error": cause["missing_error"]}}


def _saved_plan(db, row):
    cause = _decode_cause(row["cause_key"])
    value = read_json(db, row["input_blob"])
    if (row["purpose"] != _PURPOSE[cause["kind"]] or row["owner_version"] != cause["owner_version"]
            or row["function_pointer"] != cause["function_pointer"] or request_digest(value) != cause["input_digest"]):
        raise ValueError("Projection computation differs from its fixed cause/function/input.")
    return _plan(cause, value)


def _observation_plan(db, actor_id, measurement_id, decision, handle, sender_ids, *, recover=True, active=True):
    from ._evaluation_system_requests import _resolve_reply_handle

    actor, measurement, owner, definition, assignment = _definition(db, actor_id, measurement_id, decision)
    saved = db.execute("SELECT * FROM evaluation_reply_handles WHERE handle=?", (text(handle, "reply_handle"),)).fetchone()
    if saved is None:
        raise ValueError("Unknown original reply handle.")
    request = db.execute("SELECT operation FROM evaluation_system_requests WHERE system_id=? AND request_id=?",
                         (saved["system_id"], saved["request_id"])).fetchone()
    resolved = _resolve_reply_handle(db, handle, actor_run_id=actor_id, measurement_id=measurement_id,
                                    decision=decision, operation=request["operation"], require_active=False)
    base = {"kind": "observation", "actor_run_id": actor_id, "measurement_id": measurement_id, "decision": decision,
            "assignment_id": resolved["assignment_id"], "assignment_revision": resolved["assignment_revision"],
            "trigger": {"kind": "request", "reply_handle": handle, "request_revision": resolved["request_revision"],
                        "original_record_id": resolved["original_record_id"]}}
    identity = _projection_identity(base)
    previous = _find(db, identity) if recover else None
    if previous is not None:
        return _saved_plan(db, previous)
    if active:
        _resolve_reply_handle(db, handle, actor_run_id=actor_id, measurement_id=measurement_id,
                              decision=decision, operation=resolved["operation"])
    record, cut = _request_source(db, measurement, resolved["original_record_id"], _senders(db, measurement, sender_ids))
    if record["payload"]["operation"] != resolved["operation"]:
        raise ValueError("Reply handle operation differs from its original record.")
    start = None if measurement["start_json"] is None else json.loads(measurement["start_json"])
    context = {"measurement_id": measurement_id, "measurement_start": start, "measurement_end": None,
               "read_at": cut, "interval": {"start": cut, "end": cut}, "decision": decision}
    source = resolve_function_sources(db, measurement_id, slot="observe", context=context, sender_ids=sender_ids,
                                     decision=decision, request_record_id=resolved["original_record_id"])
    notice = {"type": "observation", "measurement_id": measurement_id, "decision": decision,
              "observation_id": "observation-" + identity, "phase": "initial", "available": False,
              "reply_handle": handle, "operation": resolved["operation"]}
    return {"cause": _cause(base, source, sender_ids=sender_ids, notice=notice, read_at=cut), "source": source}


def read_observation_input(store, actor_run_id, *, measurement_id, decision, reply_handle, sender_ids):
    """Read a fixed initial request plan; an admitted retry returns its saved input."""
    with database(store) as db:
        db.execute("BEGIN")
        return _observation_plan(db, actor_run_id, measurement_id, decision, reply_handle, sender_ids)


def _receipt(db, call, *, record_id=None, adapter_journal_id=None, response_digest=None):
    from ._evaluation_calls import _intent
    from ._evaluation_requests import _read_request

    if record_id is not None and adapter_journal_id is not None:
        raise ValueError("Choose exactly one original feedback trigger.")
    if record_id is not None:
        journal = _intent(db, call["call_id"])
        receipt = None if journal is None else journal["progress"].get("call_record_observations")
        observation = next((item for item in (receipt or {}).get("observations", []) if item["record_id"] == record_id), None)
        if observation is None or receipt["call_id"] != call["call_id"] or "previous_snapshot" not in observation:
            raise ValueError("Feedback requires its original saved post-reconciliation record observation.")
        row = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (record_id,)).fetchone()
        record = _record_view(db, row)
        return observation, {"kind": "record", "record_id": record_id}, record["payload"]
    if adapter_journal_id is not None:
        journal = _read_request(db, adapter_journal_id)
        receipt = journal["progress"].get("call_reconciliation")
        if not receipt or receipt["call_id"] != call["call_id"]:
            raise ValueError("Feedback method was not reconciled with this call.")
        observations = receipt["observations"]
        if response_digest is None:
            if len(observations) != 1:
                raise ValueError("Select the exact response_digest for an evolving method observation.")
            response_digest = observations[0]["response_digest"]
        observation = next((item for item in observations if item["response_digest"] == response_digest), None)
        if observation is None or any(key not in observation for key in ("snapshot", "previous_snapshot", "boundary")):
            raise ValueError("Historical method lacks its exact post-reconciliation snapshot.")
        return observation, {"kind": "method", "adapter_journal_id": adapter_journal_id,
                             "response_digest": response_digest}, None
    # A never-dispatched rejection is write-once and has no raw system record.
    state = json.loads(call["state_json"])
    if state["status"] == "cancelled" and _intent(db, call["call_id"]) is None:
        from ._candidate_services import _local_cancellation_observation

        observation = _local_cancellation_observation(db, call)
        return observation, {"kind": "local_cancellation", "candidate_service_journal_id": observation["journal_id"]}, None
    if state["status"] != "rejected" or _intent(db, call["call_id"]) is not None:
        raise ValueError("Feedback requires an immutable record/method trigger or an undispatched local rejection.")
    trigger = {"kind": "local_rejection", "call_id": call["call_id"], "snapshot_digest": request_digest(state)}
    # The actual local observation uses the known coordinator cut. It is frozen
    # by admission; it is never represented as an earlier raw message boundary.
    system = db.execute("SELECT last_position,boundary_json FROM evaluation_systems WHERE system_id=?", (call["system_id"],)).fetchone()
    known = json.loads(system["boundary_json"])
    cut = {"position": system["last_position"], "wall_time": max(call["updated_at"], known["wall_time"]), "system_time": None}
    return {"snapshot": state, "boundary": cut, "valid": True, "issue_ids": []}, trigger, None


def _feedback_plan(db, call_id, *, record_id=None, adapter_journal_id=None, response_digest=None, recover=True, frozen_context=None):
    from ._evaluation_calls import _get_call
    from ._evaluation_program_messages import _has_measurement_started

    call = _get_call(db, call_id)
    submission = read_json(db, call["submission_blob"])
    decision = submission["decision"]
    observed, trigger, raw = _receipt(db, call, record_id=record_id, adapter_journal_id=adapter_journal_id, response_digest=response_digest)
    if not observed.get("valid"):
        raise ValueError("Invalid call evidence cannot produce business feedback.")
    state = observed["snapshot"]
    _snapshot(state)
    if state["call_id"] != call_id:
        raise ValueError("Feedback snapshot belongs to a different call.")
    _, measurement, owner, definition, assignment = _definition(db, call["actor_run_id"], call["measurement_id"], decision,
        allow_unowned_rejection=trigger["kind"] == "local_rejection" and state["status"] == "rejected")
    if not _has_measurement_started(db, call["actor_run_id"], call["measurement_id"]):
        raise ValueError("Feedback requires the recipient to have joined the measurement.")
    progress = raw is not None and raw["type"] == "call_progress"
    if raw is not None and raw["type"] not in ("call_progress", "call_status", "call_result"):
        raise ValueError("This raw record is not a feedback trigger.")
    terminal = state["status"] in ("rejected", "failed", "cancelled") or (
        state["status"] == "succeeded" and state["result_status"] != "pending")
    category = "progress" if progress else "terminal" if terminal else "status"
    previous = observed.get("previous_snapshot")
    if terminal and not progress and previous is not None:
        old_business = {key: previous[key] for key in ("status", "result_status", "result", "error") if key in previous}
        new_business = {key: state[key] for key in ("status", "result_status", "result", "error") if key in state}
        if encode(old_business) == encode(new_business) and encode(previous) != encode(state):
            category = "status"  # Only uncertainty/control knowledge changed.
    feedback = {"kind": "progress" if progress else "terminal", "operation": call["operation"],
                "status": state["status"], "result_status": state["result_status"]}
    if call["arguments_blob"] is not None:
        feedback["arguments"] = read_json(db, call["arguments_blob"])
    if progress:
        feedback["progress"] = raw["data"]
    if state["result_status"] == "available":
        feedback["result"] = state["result"]
    if "error" in state:
        feedback["error"] = state["error"]
    trigger = {**trigger, "call_id": call_id, "snapshot_digest": request_digest(state),
               "feedback_digest": request_digest(feedback), "category": category}
    base = {"kind": "feedback", "actor_run_id": call["actor_run_id"], "measurement_id": call["measurement_id"],
            "decision": decision, "assignment_id": call["assignment_id"], "assignment_revision": call["assignment_revision"], "trigger": trigger}
    previous = _find(db, _projection_identity(base)) if recover else None
    if previous is not None:
        return _saved_plan(db, previous)
    cut = observed["boundary"]
    if trigger["kind"] == "local_rejection" and frozen_context is not None:
        from ._evaluation_records import _boundary

        frozen_cut = frozen_context["read_at"]
        _boundary(frozen_cut)
        if frozen_cut["position"] > cut["position"] or frozen_cut["wall_time"] < call["updated_at"]:
            raise ValueError("Local rejection projection has an impossible observation cut.")
        cut = frozen_cut
    start = None if measurement["start_json"] is None else json.loads(measurement["start_json"])
    end = None if measurement["end_json"] is None else json.loads(measurement["end_json"])
    if end is not None and (end["position"] > cut["position"] or end["wall_time"] > cut["wall_time"]):
        end = None
    context = {"measurement_id": call["measurement_id"], "measurement_start": start, "measurement_end": end,
               "read_at": cut, "interval": {"start": cut, "end": cut}, "decision": decision}
    notice = {"type": "call_feedback", "measurement_id": call["measurement_id"], "call_id": call_id,
              "category": category, "status": state["status"], "uncertainty": state["uncertainty"], "result_status": state["result_status"]}
    if category == "status" or definition is None or "response" not in definition:
        source = {"owner_version": owner, "function_pointer": None, "input": None,
                  "evidence": {"record_ids": [], "gaps": [], "errors": {}}, "missing_error": []}
    else:
        source = resolve_function_sources(db, call["measurement_id"], slot="response", context=context,
                                         sender_ids=[], decision=decision, feedback=feedback)
        if record_id is not None and any(item["kind"] == "feedback" and source["input"]["sources"][name]["available"]
                                         for name, item in definition["response"]["sources"].items()):
            source["evidence"]["record_ids"].append(record_id)
    return {"cause": _cause(base, source, sender_ids=[], notice=notice, read_at=cut), "source": source}


def read_feedback_input(store, call_id, *, record_id=None, adapter_journal_id=None, response_digest=None):
    """Select one saved post-merge feedback receipt, never the latest call state."""
    with database(store) as db:
        db.execute("BEGIN")
        return _feedback_plan(db, call_id, record_id=record_id, adapter_journal_id=adapter_journal_id,
                              response_digest=response_digest)


def _validate_plan(db, plan, *, active):
    _shape(plan, ("cause", "source"), label="projection plan")
    cause = _decode_cause(plan["cause"])
    if cause["kind"] == "observation":
        if cause["trigger"]["kind"] == "request":
            rebuilt = _observation_plan(db, cause["actor_run_id"], cause["measurement_id"], cause["decision"],
                cause["trigger"]["reply_handle"], cause["sender_ids"], recover=False, active=active)
        else:
            from ._continuous_observations import _continuous_plan, _REQUEST
            trigger = {key: value for key, value in cause["trigger"].items() if key not in _REQUEST}
            rebuilt = _continuous_plan(db, cause["actor_run_id"], cause["measurement_id"], cause["decision"],
                cause["sender_ids"], trigger, reply_handle=cause["trigger"].get("reply_handle"), recover=False, active=active,
                frozen_assignment=None if active else (cause["assignment_id"], cause["assignment_revision"]))
    else:
        trigger = cause["trigger"]
        rebuilt = _feedback_plan(db, trigger["call_id"], record_id=trigger.get("record_id"),
            adapter_journal_id=trigger.get("adapter_journal_id"), response_digest=trigger.get("response_digest"),
            recover=False, frozen_context={"read_at": cause["read_at"]})
    if encode(rebuilt) != encode(plan):
        raise ValueError("Projection plan differs from its exact fixed source, trigger, authority or recipient.")
    return cause


def _delivery(db, cause):
    from ._evaluation_program_messages import _read_program_message

    exists = db.execute("""SELECT 1 FROM evaluation_program_messages
        WHERE actor_run_id=? AND direction='outbound' AND message_id=?""", (cause["actor_run_id"], cause["delivery_id"])).fetchone()
    return _read_program_message(db, cause["actor_run_id"], "outbound", cause["delivery_id"]) if exists else None


def _view(db, row):
    plan = _saved_plan(db, row)
    cause = plan["cause"]
    result = {"projection_id": cause["identity"], "computation_id": row["computation_id"], **plan,
              "delivery_id": cause["delivery_id"], "delivery": _delivery(db, cause),
              "finished_at": row["finished_at"], "resolution": json.loads(row["resolution_json"]),
              "error": None if row["error_json"] is None else json.loads(row["error_json"])}
    if row["output_blob"] is not None:
        result["output"] = read_json(db, row["output_blob"])
    return result


def read_projection(store, computation_id):
    """Read trusted projection evidence; this grants no program delivery rights."""
    with database(store) as db:
        db.execute("BEGIN")
        return _view(db, _get_computation(db, computation_id))


def _can_append(db, cause):
    from ._evaluation_program_messages import _can_deliver_program

    if not _can_deliver_program(db, cause["actor_run_id"]):
        return False
    if cause["kind"] == "observation":
        from ._continuous_observations import current_observation_authority
        return current_observation_authority(db, cause)
    return True


def _issue_once(db, cause, kind, evidence):
    body = {"projection_id": cause["identity"], **evidence}
    run_id = _get_measurement(db, cause["measurement_id"])["evaluation_run_id"]
    for row in db.execute("SELECT issue_id,evidence_blob FROM evaluation_evidence_issues WHERE evaluation_run_id=? AND kind=?", (run_id, kind)):
        if read_json(db, row["evidence_blob"]) == body:
            return row["issue_id"]
    return record_issue(db, kind, body, evaluation_run_id=run_id)


def _notice(db, plan, timestamp):
    from ._evaluation_program_messages import _append_program_message

    cause = plan["cause"]
    existing = _delivery(db, cause)
    if existing is not None:
        return existing, None
    if not _can_append(db, cause):
        _issue_once(db, cause, "projection_delivery_suppressed", {"reason": "Recipient no longer has delivery authority."})
        return None, None
    return _append_program_message(db, cause["actor_run_id"], cause["delivery_id"], cause["notice"], at=timestamp)


def admit_projection(store, plan, *, resolution=None, at=None):
    """Freeze a validated projection input/cause before any function execution.

    The caller prepares a FunctionRuntime resolution against ``plan['source']``.
    Missing required Sources record a pre-execution failure with no attempt.
    Status-only or undeclared-response notices append without a computation.
    ``finish_projection`` consumes the actual immutable computation output.
    """
    plan, timestamp, conflict = json_copy(plan), finite_time(at), None
    cause = _decode_cause(plan["cause"])
    with database(store) as db, transaction(db):
        existing = _find(db, cause["identity"])
        if existing is not None:
            original = _saved_plan(db, existing)
            repeated_feedback = False
            if cause["kind"] == "feedback" and encode(original) != encode(plan):
                try:
                    _validate_plan(db, plan, active=False)
                    repeated_feedback = True
                except ValueError:
                    pass
            if not repeated_feedback and (encode(original) != encode(plan) or (resolution is not None
                    and encode(json.loads(existing["resolution_json"])) != encode(json_copy(resolution)))):
                identifier = _issue_once(db, cause, "projection_identity_conflict", {"original": original, "attempted": plan})
                conflict = IdentityConflict("Projection identity already has different fixed content.", issue_id=identifier)
            result = _view(db, existing)
        else:
            previous_notice = _delivery(db, cause) if cause["function_pointer"] is None else None
            if previous_notice is not None:
                _validate_plan(db, plan, active=False)
                if encode(previous_notice["envelope"]["payload"]) != encode(cause["notice"]):
                    raise ValueError("Frozen notice differs from the original feedback.")
                return {"projection_id": cause["identity"], "computation_id": None, **plan,
                        "delivery_id": cause["delivery_id"], "delivery": previous_notice}
            cause = _validate_plan(db, plan, active=True)
            measurement = _get_measurement(db, cause["measurement_id"])
            run = get_run(db, measurement["evaluation_run_id"])
            actor = get_actor(db, cause["actor_run_id"])
            if run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                raise ValueError("Evaluation activity has ended; no new projection calculation can begin.")
            if timestamp < max(actor["admitted_at"], measurement["created_at"], cause["read_at"]["wall_time"]):
                raise ValueError("Projection admission cannot precede its recipient, measurement or trigger boundary.")
            source = plan["source"]
            if not _can_append(db, cause):
                _issue_once(db, cause, "projection_delivery_suppressed", {"reason": "Recipient no longer has delivery authority."})
                result = {"projection_id": cause["identity"], "computation_id": None, **plan,
                          "delivery_id": cause["delivery_id"], "delivery": None}
            elif source["function_pointer"] is None:
                if resolution is not None:
                    raise ValueError("A status-only notice has no FunctionRef resolution.")
                delivery, conflict = _notice(db, plan, timestamp)
                result = {"projection_id": cause["identity"], "computation_id": None, **plan,
                          "delivery_id": cause["delivery_id"], "delivery": delivery}
            else:
                _owned_function(db, run, source["owner_version"], source["function_pointer"])
                if timestamp < source["input"]["context"]["read_at"]["wall_time"]:
                    raise ValueError("Projection admission cannot precede its frozen read boundary.")
                if cause["kind"] == "observation" and "reply_handle" in cause["trigger"]:
                    handle = db.execute("SELECT issued_at FROM evaluation_reply_handles WHERE handle=?", (cause["trigger"]["reply_handle"],)).fetchone()
                    if timestamp < handle["issued_at"]:
                        raise ValueError("Projection admission cannot precede its reply assignment.")
                if not source["missing_error"] and not isinstance(resolution, dict):
                    raise ValueError("An executable projection requires its fixed FunctionRuntime resolution.")
                if source["missing_error"] and resolution is not None:
                    raise ValueError("Unavailable required Sources must not receive an execution resolution.")
                computation_id = "computation-" + uuid4().hex
                failure = {"kind": "source_unavailable", "missing_error": source["missing_error"], "evidence": source["evidence"]} if source["missing_error"] else None
                db.execute("""INSERT INTO evaluation_computations
                    (computation_id,evaluation_run_id,purpose,owner_version,function_pointer,cause_key,input_blob,
                     resolution_json,error_json,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (computation_id, run["id"], _PURPOSE[cause["kind"]], source["owner_version"], source["function_pointer"],
                     encode(cause), put_json(db, source["input"]), encode({} if failure else json_copy(resolution)),
                     None if failure is None else encode(failure), None if failure is None else timestamp))
                _attach_record_ids(db, cause["measurement_id"], source["evidence"]["record_ids"])
                result = _view(db, _get_computation(db, computation_id))
    if conflict is not None:
        raise conflict
    return result


def _projection_measurement_ids(db, row):
    """Strict association used before FunctionRuntime allocates an execution."""
    plan = _saved_plan(db, row)
    cause = _validate_plan(db, plan, active=False)
    measurement = _get_measurement(db, cause["measurement_id"])
    if row["evaluation_run_id"] != measurement["evaluation_run_id"]:
        raise ValueError("Projection computation belongs to another Evaluation.")
    return [cause["measurement_id"]]


def _projection_payload(db, row, cause):
    payload = json_copy(cause["notice"])
    if row["output_blob"] is None:
        if row["error_json"] is None:
            raise ValueError("Finished projection has neither an output nor a recorded error.")
        return payload, True, []
    measurement = _get_measurement(db, cause["measurement_id"])
    _, declaration = _source_declaration(db, measurement, row["owner_version"], row["function_pointer"])
    output = read_json(db, row["output_blob"])
    issues = _value_issues(output, declaration["schema"], "Projection output")
    if not issues:
        payload["data"] = output
        if cause["kind"] == "observation":
            payload["available"] = True
    return payload, bool(issues), issues


def _matches_finished_projection(db, row, cause, message):
    if row["finished_at"] is None or message["first_recorded_at"] < row["finished_at"]:
        return False
    payload, _, _ = _projection_payload(db, row, cause)
    return encode(message["envelope"]["payload"]) == encode(payload)


def finish_projection(store, computation_id, *, at=None):
    """Freeze a safe delivery after actual output/failure; never mutate call state.

    Schema-invalid output remains in its computation. Detailed source/function
    errors are author evidence only. A revoked observation or closed recipient
    retains its computation without appending new Candidate data.
    """
    from ._evaluation_program_messages import _append_program_message

    timestamp, conflict = finite_time(at), None
    with database(store) as db, transaction(db):
        row = _get_computation(db, computation_id)
        plan = _saved_plan(db, row)
        cause = plan["cause"]
        existing = _delivery(db, cause)
        if existing is not None:
            if cause["kind"] == "observation" and not _matches_finished_projection(db, row, cause, existing):
                raise ValueError("Stored observation does not match its finished projection.")
            return _view(db, row)
        if row["finished_at"] is None:
            return _view(db, row)
        if timestamp < row["finished_at"]:
            raise ValueError("Projection delivery cannot precede computation completion.")
        if row["finished_at"] < cause["read_at"]["wall_time"]:
            raise ValueError("Projection computation cannot finish before its fixed input boundary.")
        if cause["kind"] == "observation" and "reply_handle" in cause["trigger"]:
            issued = db.execute("SELECT issued_at FROM evaluation_reply_handles WHERE handle=?",
                                (cause["trigger"]["reply_handle"],)).fetchone()[0]
            if row["finished_at"] < issued:
                raise ValueError("Projection computation cannot finish before its reply assignment.")
        _projection_measurement_ids(db, row)
        if not _can_append(db, cause):
            _issue_once(db, cause, "projection_delivery_suppressed", {"reason": "Recipient no longer has delivery authority."})
            return _view(db, row)
        payload, failed, issues = _projection_payload(db, row, cause)
        if issues:
            _issue_once(db, cause, "projection_output_invalid", {"computation_id": computation_id, "issues": issues})
        if failed:
            _issue_once(db, cause, "projection_failed", {"computation_id": computation_id})
        _, conflict = _append_program_message(db, cause["actor_run_id"], cause["delivery_id"], payload, at=timestamp)
        result = _view(db, row)
    if conflict is not None:
        raise conflict
    return result
