"""Controller-independent completion of one admitted guarded batch.

No workload launch or business service dispatch in this process. A trusted parent
pins a single running Procedure before its execution guard can release it.
The monitor can publish a confirmed terminal observation and settle a complete
ledger. It can drain an owned private connection and recover an already
submitted batch call through its original guarded provider.
Unresolved service, access, connection and score effects remain open.
"""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

from ._batch_adapter_host_rpc import ChannelClosed
from ._content_identity import request_digest
from ._docker_execution_contract import FORMAT
from ._docker_execution_host_guard import _verify_target
from ._docker_execution_journal import SubmissionConflict
from ._docker_execution_procedure_host import GuardedProcedureHost
from ._evaluation_budget_reservations import BudgetAdmissionRejected
from ._evaluation_execution_deadlines import hard_terminal, require_window
from ._evaluation_executions import read_execution, update_execution
from ._evaluation_lifecycle import _blockers
from ._evaluation_records import _connection, _connection_view, close_connection, read_connection
from ._evaluation_requests import _read_request
from ._evaluation_wall_time import applied_wall_time_limits
from ._experiment_store import encode, read_database
from .docker_execution_backend import DockerExecutionBackend
from .evaluation_ledger import read_evaluation, record_actor_state
from .sdk.protocol import decode_json, encode_json


_CHILD = """import sys
sys.path.insert(0, sys.argv[1])
from optpilot._guarded_settlement import _main
_main(int(sys.argv[2]))
"""
_MAX_BYTES = 64 * 1024


def _inode(path):
    item = path.stat()
    return [item.st_dev, item.st_ino]


def _check_scope(offer, run, execution, host, limits):
    """Authenticate both sides of the ledger / deployment boundary."""
    submission = "procedure:" + run["procedure_run_id"]
    batch = run["resolution"]["batch"]
    request = execution["request"]
    start = execution["input"]["stdin"]["start"]
    if (run["id"] != offer["run"] or run["admitted_at"] is None
            or execution["execution_id"] != offer["execution"]
            or execution["backend_id"] != host.backend_id
            or execution["cause_journal_id"] is not None
            or execution["submission_id"] != submission
            or execution["backend_execution_id"] != offer["container"]
            or execution["request_digest"] != offer["digest"]
            or request_digest(request) != offer["digest"]
            or request.get("format") != FORMAT
            or request.get("image_id") != host.backend.config["image_id"]
            or request["implementation"] != host.backend.implementation
            or request["hard_deadline"] != offer["deadline"]
            or start["program_run_id"] != run["procedure_run_id"] or start["role"] != "procedure"
            or execution["links"] != [{"kind": "evaluation_run", "id": run["id"]},
                                      {"kind": "program_run", "id": run["procedure_run_id"]}]
            or encode(batch["procedure_backend"]) != encode(execution["backend_binding"])
            or encode(batch["procedure_description"]) != encode(execution["backend_description"])
            or encode(host.backend.config) != encode(execution["backend_binding"]["config"])):
        raise SubmissionConflict("Guarded settlement is not bound to the original Procedure.")
    host.verify(request, execution["input"], limits)


def _bound(offer, host):
    path = Path(offer["store"])
    if _inode(path / "experiments.sqlite3") != offer["ledger"]:
        raise SubmissionConflict("The admitted Evaluation ledger was replaced.")
    run = read_evaluation(path, offer["run"])
    execution = read_execution(path, offer["execution"])
    _check_scope(offer, run, execution, host, applied_wall_time_limits(path, run["id"]))
    return run, execution


def _adapter(offer, run):
    ref = offer["adapter"]
    batch_host = run["resolution"]["batch"]["host"]
    if ref is None:
        if "backend_binding" in batch_host:
            raise SubmissionConflict("Missing guarded Adapter handoff.")
        return None
    item = read_execution(offer["store"], ref["execution"])
    if (item["execution_id"] != ref["execution"] or item["submission_id"] != "adapter:" + run["id"]
            or item["cause_journal_id"] is not None
            or encode(item["backend_binding"]) != encode(batch_host["backend_binding"])
            or encode(item["backend_description"]) != encode(batch_host["backend_description"])
            or encode(ref["config"]) != encode(item["backend_binding"]["config"])
            or item["request"].get("hard_deadline") != offer["deadline"]
            or item["links"] != [{"kind": "evaluation_run", "id": run["id"]}]):
        raise SubmissionConflict("Guarded settlement is not bound to the original Adapter.")
    backend = DockerExecutionBackend(**ref["config"])
    if backend.backend_id != item["backend_id"]:
        raise SubmissionConflict("Adapter deployment changed.")
    return backend


def _cleanup_only(request, connection, binding):
    """Only replay a saved coordinator read or this executor's exact cleanup."""
    from ._batch_runner import cleanup_request_id

    cid, run_id = connection["connection_id"], connection["evaluation_run_id"]
    marker = request["progress"].get("adapter_transport")
    if (request["channel"] != "adapter" or request["evaluation_run_id"] != run_id
            or request["connection_id"] != cid or request["environment_version"] != connection["environment_version"]
            or any(request[k] is not None for k in ("parent_journal_id", "step_key", "actor_run_id"))
            or (marker is not None and encode(marker.get("binding")) != encode(binding))):
        return False
    if request["method"] == "close":
        return (request["request_id"] == cleanup_request_id(run_id, cid)
                and request["params"] == {"connection_id": cid, "action": "terminate"})
    return (request["method"] == "poll" and request["request_id"].startswith("batch-read:")
            and request["params"] == {"connection_id": cid, "after": connection["poll_cursor"], "limit": 100})


def _wire_ok(request, binding, value):
    marker = request["progress"].get("adapter_transport", {})
    terminal = request["terminal"]
    return (encode(terminal) == encode({"outcome": "ok", "value": value})
            and encode(marker.get("binding")) == encode(binding)
            and marker.get("received", {}).get("result_digest") == request_digest(terminal))


def _saved_observation(request, connection, calls):
    """Authorize an interrupted read or the exact SDK termination intent."""
    cid, binding = connection["connection_id"], connection["resolution"]
    marker = request["progress"].get("adapter_transport")
    params = request["params"]
    call_id = params.get("call_id")
    if (call_id not in calls or request["channel"] != "adapter" or request["connection_id"] != cid
            or request["environment_version"] != connection["environment_version"]
            or request["evaluation_run_id"] != connection["evaluation_run_id"]
            or any(request[k] is not None for k in ("actor_run_id", "step_key", "parent_journal_id"))
            or (marker is not None and encode(marker.get("binding")) != encode(binding))):
        return False
    if request["terminal"] is not None and not _wire_ok(request, binding, request["terminal"].get("value")):
        return False
    if request["method"] == "inspect_call":
        return (request["request_id"].startswith("batch-read:")
                and params == {"connection_id": cid, "call_id": call_id})
    key = "terminate:" + connection["system_id"] + ":" + call_id
    return (request["method"] == "cancel_call" and request["request_id"] == "batch:cleanup:" + key
            and params == {"connection_id": cid, "call_id": call_id, "cancel_id": key})


def _observations(db, connection):
    rows = db.execute("""SELECT journal_id FROM evaluation_requests
        WHERE connection_id=? AND channel='adapter' AND method IN ('inspect_call','cancel_call')
        AND (terminal_json IS NULL OR json_extract(progress_json,'$.call_reconciliation.observations[#-1].response_kind')
            IS NOT json_extract(terminal_json,'$.outcome')) ORDER BY rowid""", (connection["connection_id"],))
    return [_read_request(db, row[0]) for row in rows]


def _bound_calls(db, run, connection, worker, allowed):
    """Allow only already admitted requests linked to original, released work.

    Unrelated executions, open services and measurements missing their
    original submission remain blockers. No worker is inferred from a label.
    """
    from ._evaluation_call_updates import _request_target
    from ._evaluation_calls import _call_view, _get_call
    from ._evaluation_executions import _read_execution
    from ._evaluation_measurements import _get_measurement, _measurement_view
    from ._evaluation_store import fixed_definition

    run_id, cid, binding = run["id"], connection["connection_id"], connection["resolution"]
    env = fixed_definition(db, connection["environment_version"], "Environment")["spec"]
    backend = env["backends"][env["config"]["backend"]]
    if worker is None or encode(worker["config"]) != encode(backend["config"]):
        return None
    measures = {}
    for item in db.execute("SELECT measurement_id FROM evaluation_measurements WHERE evaluation_run_id=?", (run_id,)):
        mid = item[0]
        measurement = _measurement_view(db, _get_measurement(db, mid))
        if (measurement["connection_id"] != cid or measurement["start"] is None or measurement["trial_submission_id"]
                or measurement["status"] not in ("running", "closing", "cancelled", "failed", "completed")):
            return None
        instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
        if any(instance["background"].values()):
            return None
        candidate = measurement["candidate_run_id"]
        allowed.update({"candidates/" + candidate, "measurements/" + mid})
        for assignment in measurement["assignments"]:
            actor = db.execute("SELECT * FROM evaluation_actors WHERE run_id=?", (assignment["actor_run_id"],)).fetchone()
            if (not actor or not actor["managed"] or actor["candidate_run_id"] != candidate
                    or actor["role"] != "candidate" or actor["evaluation_run_id"] != run_id):
                return None
            allowed.update({"actors/" + actor["run_id"], "controls/" + assignment["assignment_id"]})
            pending = assignment["pending_journal_id"]
            if pending:
                revoke = _read_request(db, pending)
                if revoke["method"] != "set_access" or revoke["params"].get("active") is not False:
                    return None
                allowed.add("requests/" + pending)
        calls = []
        for row in db.execute("SELECT call_id FROM evaluation_calls WHERE measurement_id=?", (mid,)):
            call = _call_view(db, _get_call(db, row[0]))
            if not call["adapter_journal_id"] or len(call["execution_ids"]) != 1:
                return None
            original = _read_request(db, call["adapter_journal_id"])
            _request_target(db, call, original)
            if (original["method"] != "submit_call" or not original["terminal"]
                    or not _wire_ok(original, binding, original["terminal"].get("value"))):
                return None
            eid = call["execution_ids"][0]
            execution = _read_execution(db, eid)
            if (execution["backend_id"] != worker["backend_id"]
                    or encode(execution["backend_binding"]) != encode(backend)
                    or execution["cause_journal_id"] != original["journal_id"]
                    or execution["submission_id"] != "batch:" + binding["provider_id"] + ":" + row[0]
                    or not execution["backend_execution_id"] or execution["request"].get("host_guard") != "pid1-usr1.v1"
                    or execution["links"] != [{"kind": "evaluation_run", "id": run_id},
                                              {"kind": "measurement", "id": mid}, {"kind": "call", "id": row[0]}]):
                return None
            allowed.update({"calls/" + row[0], "executions/" + eid})
            for use in db.execute("SELECT ordinal FROM evaluation_execution_uses WHERE measurement_id=? AND execution_id=?",
                                  (mid, eid)):
                allowed.add(f"measurements/{mid}/execution_use/{use[0]}")
            calls.append(row[0])
        if not calls:
            return None
        measures[mid] = {"original": measurement["submission"], "calls": calls, "request": None}
    if not measures:
        return None
    all_calls = {cid for work in measures.values() for cid in work["calls"]}
    for request in _observations(db, connection):
        if not _saved_observation(request, connection, all_calls):
            return None
        allowed.add("requests/" + request["journal_id"])
    for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=? AND channel='service' "
                          "AND method='measure'", (run_id,)):
        request = _read_request(db, row[0])
        content = {"request": request["params"]["request"], "actor_run_id": run["procedure_run_id"], "evaluation_run_id": run_id}
        match = next((m for m in measures.values() if encode(m["original"]) == encode(content)), None)
        receipt = request["progress"].get("procedure_service", {})
        if (not match or match["request"] or request["actor_run_id"] != run["procedure_run_id"]
                or receipt.get("handler_dispatched") is not True
                or receipt.get("contract_digest") != request_digest(run["resolution"]["procedure_services"])):
            return None
        match["request"] = request
        allowed.add("requests/" + row[0])
    if any(m["request"] is None for m in measures.values()):
        return None
    return measures


def _recovery_scope(store, run, adapter_id, worker):
    """Resolve the private system and exact set of recoverable effects in one read."""
    run_id = run["id"]
    batch = run["resolution"]["batch"]
    with read_database(store) as db:
        rows = list(db.execute("SELECT connection_id FROM evaluation_connections WHERE evaluation_run_id=?", (run_id,)))
        if len(rows) != 1:
            return None
        cid = rows[0][0]
        connection = _connection_view(db, _connection(db, cid))
        if (connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None
                or db.execute("SELECT 1 FROM evaluation_connections WHERE system_id=? AND connection_id<>?",
                              (connection["system_id"], cid)).fetchone()):
            return None
        opened = _read_request(db, connection["open_journal_id"])
        if not opened["parent_journal_id"]:
            return None
        service = _read_request(db, opened["parent_journal_id"])
        binding = connection["resolution"]
        session = connection["session"]
        if (opened["channel"] != "adapter" or opened["method"] != "open" or opened["step_key"] != "open"
                or opened["request_id"] != "batch:" + service["journal_id"] + ":open"
                or opened["params"]["mode"] != "create" or opened["params"]["events"]
                or opened["evaluation_run_id"] != run_id or opened["environment_version"] != connection["environment_version"]
                or service["channel"] != "service" or service["method"] != "open_system"
                or service["scope_id"] != run["procedure_run_id"] or service["actor_run_id"] != run["procedure_run_id"]
                or service["evaluation_run_id"] != run_id
                or encode(service["terminal"]) != encode(opened["terminal"]) or not _wire_ok(opened, binding, session)
                or batch["coordinator_id"] != "coordinator:" + run_id or session["coordinator_id"] != batch["coordinator_id"]
                or session["connection_id"] != cid or session["system_id"] != connection["system_id"]
                or encode(binding["deployment"]) != encode(batch["host"])):
            return None
        allowed = {"executions/" + adapter_id, "connections/" + cid}
        measures = {}
        if db.execute("SELECT 1 FROM evaluation_measurements WHERE evaluation_run_id=?", (run_id,)).fetchone():
            measures = _bound_calls(db, run, connection, worker, allowed)
            if not measures:
                return None
        methods = {"service": {"open_system"}, "adapter": {"describe", "open", "poll", "close"}}
        if measures:
            methods["service"].update(("start_candidate", "measure", "end_measurement", "get_measurement",
                                       "score", "close_candidate"))
            methods["adapter"].update(("set_access", "submit_call", "inspect_call", "cancel_call"))
        for channel, method in db.execute("SELECT DISTINCT channel,method FROM evaluation_requests WHERE evaluation_run_id=?",
                                          (run_id,)):
            if method not in methods.get(channel, ()):
                return None
        for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE connection_id=?
                AND (method='close' OR (method='poll' AND json_type(progress_json,'$.record_ingestion') IS NULL))""", (cid,)):
            if not _cleanup_only(_read_request(db, row[0]), connection, binding):
                return None
            allowed.add("requests/" + row[0])
        if any(item["path"] not in allowed for item in _blockers(db, run_id, settled=True)[0]):
            return None
        return connection, measures


def _matches_session(store, connection, host, *, require_cursor=True):
    cid = connection["connection_id"]
    binding = {"provider_id": host.provider_id, "deployment": host.deployment}
    if encode(connection["resolution"]) != encode(binding) or connection["environment_version"] != host.environment_version:
        return False
    metadata = host.session_metadata(cid)
    with read_database(store) as db:
        stream = db.execute("""SELECT 1 FROM evaluation_message_streams WHERE sender_id=?
            AND system_id=? AND environment_version=? AND registration_connection_id=?""",
            (metadata["sender_id"], connection["system_id"], host.environment_version, cid)).fetchone()
    return (stream is not None and metadata["provider_id"] == host.provider_id
            and metadata["connection_id"] == cid and metadata["system_id"] == connection["system_id"]
            and metadata["coordinator_id"] == connection["session"]["coordinator_id"]
            and (not require_cursor or metadata["cursor"] == connection["poll_cursor"]))


def _close_idle(coordinator, connection):
    from ._batch_runner import request_connection_cleanup

    cid = connection["connection_id"]
    if not _matches_session(coordinator.store, connection, coordinator.host):
        return False
    if coordinator.poll(cid) is None:
        return False
    reply = request_connection_cleanup(coordinator, connection["evaluation_run_id"], cid, "terminate")
    binding = connection["resolution"]
    if (not _cleanup_only(reply, connection, binding)
            or not _wire_ok(reply, binding, {"disconnected": True, "terminated": True})):
        return False
    if coordinator.poll(cid) is None or not _matches_session(
            coordinator.store, read_connection(coordinator.store, cid), coordinator.host):
        return False
    close_connection(coordinator.store, close_journal_id=reply["journal_id"], coordinator_id=coordinator.coordinator_id)
    return True


def _observe_call(coordinator, call_id, request):
    from ._evaluation_call_updates import reconcile_call_request

    reply = coordinator.dispatch(request["journal_id"])
    if not reply["terminal"] or not _wire_ok(reply, coordinator.transport.binding, reply["terminal"].get("value")):
        return False
    reconcile_call_request(coordinator.store, call_id, adapter_journal_id=request["journal_id"],
                           coordinator_id=coordinator.coordinator_id)
    return True


def _confirm_call(coordinator, connection, call_id):
    """Cancellation is an intent. Require fresh SDK and native observations."""
    from ._evaluation_calls import read_call

    store, cid = coordinator.store, connection["connection_id"]
    with read_database(store) as db:
        pending = [r for r in _observations(db, connection) if r["params"].get("call_id") == call_id]
    confirmed = True
    for request in pending:
        if not _saved_observation(request, connection, {call_id}):
            return False
        if not _observe_call(coordinator, call_id, request):
            if request["method"] == "inspect_call":
                return False
            confirmed = False
    call = read_call(store, call_id)
    if (call["state"]["status"] not in ("succeeded", "failed", "cancelled", "rejected")
            and not any(r["method"] == "cancel_call" for r in pending)):
        key = "terminate:" + call["system_id"] + ":" + call_id
        intent = coordinator.adapter_request("cancel_call", {"connection_id": cid, "call_id": call_id, "cancel_id": key},
                                             identity="batch:cleanup:" + key, connection=cid)
        confirmed = _observe_call(coordinator, call_id, intent)
    # A lost cancellation receipt must not prevent a read of the actual stop.
    # An outstanding cancellation still blocks closure independently.
    request = coordinator.adapter_request("inspect_call", {"connection_id": cid, "call_id": call_id}, connection=cid)
    if not _observe_call(coordinator, call_id, request) or coordinator.poll(cid) is None:
        return False
    state = read_call(store, call_id)["state"]
    execution = read_execution(store, call["execution_ids"][0])
    return (confirmed and not state["uncertainty"] and not state["uncertain_about"] and state["result_status"] != "pending"
            and state["status"] in ("succeeded", "failed", "cancelled") and state["status"] == execution["state"]["status"]
            and execution["result"]["status"] != "pending" and hard_terminal(execution))

def _drain(coordinator, connection, measures, procedure, reason):
    from ._guarded_batch_adapter import confirm_guarded_measurement, finish_guarded_measurement
    from ._evaluation_requests import lookup_request

    store, cid = coordinator.store, connection["connection_id"]
    submission = "procedure:" + next(iter(measures.values()))["original"]["actor_run_id"]
    # A receipt can be durable at the provider but not yet ingested. Verify
    # the owner before reading, then the acknowledged cursor before writing.
    if (not _matches_session(store, connection, coordinator.host, require_cursor=False)
            or coordinator.poll(cid) is None or not _matches_session(store, read_connection(store, cid), coordinator.host)):
        return False
    for mid, work in measures.items():
        journal = work["request"]
        with procedure.store.database() as db:
            row = db.execute("SELECT request FROM requests WHERE submission=? AND request_id=?",
                             (submission, journal["request_id"])).fetchone()
            if row is None or decode_json(row[0].encode()) != {
                    "id": journal["request_id"], "method": "measure", "params": journal["params"]}:
                raise SubmissionConflict("The original Procedure did not issue this measure request.")
        if not finish_guarded_measurement(coordinator, mid, reason=reason):
            return False
        if not all(_confirm_call(coordinator, connection, call_id) for call_id in work["calls"]):
            return False
        if not confirm_guarded_measurement(coordinator, mid):
            return False
        reply = lookup_request(store, journal["journal_id"])["terminal"]
        if reply != {"outcome": "ok", "value": mid}:
            return False
        procedure.reply(submission, {"id": journal["request_id"], **reply})
    return True


def _settle_adapter(offer, run, backend, *, procedure=None, status=None):
    from ._batch_execution import GuardedCleanupBroker
    from ._batch_measurements import BatchMeasurementCoordinator
    from ._batch_runner import settle_if_ready
    from ._guarded_batch_adapter import reconcile_guarded_adapter, reconnect_guarded_adapter

    store, run_id, adapter_id = offer["store"], run["id"], offer["adapter"]["execution"]
    # Native exit never supplies a missing system/connection receipt.
    if reconcile_guarded_adapter(store, run_id, adapter_id, backend):
        return not settle_if_ready(store, run_id)
    require_window(offer["deadline"])
    worker = offer["adapter"].get("worker")
    scope = _recovery_scope(store, run, adapter_id, worker)
    if scope is None:
        return False
    connection, measures = scope
    with ExitStack() as stack:
        factory = None
        if measures:
            if procedure is None or status not in ("failed", "cancelled", "succeeded"):
                return False
            simulation = DockerExecutionBackend(**worker["config"])
            if simulation.backend_id != worker["backend_id"]:
                raise SubmissionConflict("Warm recovery requires the original simulation worker.")

            def close_reader():
                if simulation._engine_reader is not None:
                    simulation._engine_reader.close()

            stack.callback(close_reader)

            def factory(provider_id, deployment):
                batch = run["resolution"]["batch"]
                return GuardedCleanupBroker(store, run_id=run_id, environment_version=connection["environment_version"],
                    provider_id=provider_id, deployment=deployment, coordinator_id=batch["coordinator_id"],
                    backend=simulation, budget_description=batch.get("simulation_description"))

        host = stack.enter_context(reconnect_guarded_adapter(store, run_id, adapter_id, backend, broker_factory=factory))
        if _inode(host.state_dir / ".host.lock") != offer["adapter"]["lock"]:
            raise SubmissionConflict("The original Adapter ownership lock was replaced.")
        coordinator = BatchMeasurementCoordinator(store, run_id, environment_version=host.environment_version,
            coordinator_id=run["resolution"]["batch"]["coordinator_id"], host=host, transport=host.attach(),
            function_backend=None)
        if measures:
            if not _drain(coordinator, connection, measures, procedure, "cancelled" if status == "cancelled" else "failed"):
                return False
            connection = read_connection(store, connection["connection_id"])
            with read_database(store) as db:
                remaining = _blockers(db, run_id, settled=True)[0]
                allowed = {"connections/" + connection["connection_id"], "executions/" + adapter_id}
                if any(item["path"] not in allowed for item in remaining):
                    return False
        if not _close_idle(coordinator, connection):
            return False
        return not settle_if_ready(store, run_id, adapter_id=adapter_id, finish_adapter=host.finish_guarded)


def _reconcile(offer, host, adapter, job):
    from ._batch_runner import settle_if_ready

    store, identity = offer["store"], offer["container"]
    run, execution = _bound(offer, host)
    if run["sealed_at"] is not None:
        return True
    submission = execution["submission_id"]
    # Do not infer a terminal from a dead parent, elapsed time or empty logs.
    state = host.backend.inspect(submission, identity)
    if (state.get("backend_execution_id") != identity or state["status"] not in ("succeeded", "failed", "cancelled")
            or not hard_terminal({**execution, "state": state})):
        return False
    native = state["native"]
    if (native["state"]["StartedAt"] != job["native"]["State"]["StartedAt"]
            or native["created_at"] != job["native"]["Created"]):
        raise SubmissionConflict("Procedure incarnation changed at settlement.")
    result = host.results(identity)
    if result["status"] == "pending":
        return False
    if execution["state"] != state or execution["result"] != result:
        update_execution(store, offer["execution"], state=state, result=result)
    record_actor_state(store, run["procedure_run_id"], {"status": state["status"], "uncertainty": False,
                       "execution_ids": [offer["execution"]], "candidates": None})
    if adapter is not None:
        return _settle_adapter(offer, run, adapter, procedure=host, status=state["status"])
    return not settle_if_ready(store, run["id"])


def _monitor(offer, host, adapter, *, armed):
    """Observe the original sandbox without holding a controller or service lock."""
    _, execution = _bound(offer, host)
    submission = execution["submission_id"]
    _, job = host._original_job(submission)
    if (job["container_id"] != offer["container"] or job["phase"] != "start_intent"
            or request_digest(job["request"]) != offer["digest"]
            or job["native"]["State"]["StartedAt"] != offer["started"]):
        raise SubmissionConflict("Guarded settlement cannot adopt a changed job.")
    host.backend._connect()
    # A local journal match alone does not prove the live incarnation. Never
    # authorize the controller to release work against an unchecked target.
    _verify_target(host.backend._inspect(offer["container"], job["request"]), job)
    armed()
    while time.time() < offer["deadline"]:
        try:
            current = host.backend._inspect(offer["container"], job["request"])
            if not _verify_target(current, job):
                with host.store.lock(submission, kind="settlement", wait=False):
                    if _reconcile(offer, host, adapter, job):
                        return
        except (OSError, ChannelClosed, BudgetAdmissionRejected):
            pass  # Transient observation failure or the original controller is still settling.
        remaining = offer["deadline"] - time.time()
        if remaining > 0:
            time.sleep(min(remaining, .05 if remaining < 3 else .4))


def _main(fd):
    offer = decode_json(sys.stdin.buffer.read(_MAX_BYTES + 1), max_bytes=_MAX_BYTES)
    backend = DockerExecutionBackend(**offer["config"])
    host = GuardedProcedureHost(backend)
    adapter = None
    try:
        run, _ = _bound(offer, host)
        adapter = _adapter(offer, run)

        def ready():
            token = request_digest(offer).encode()
            if os.write(fd, token) != len(token):
                raise SubmissionConflict("Completion monitor could not persist its ownership token.")
            os.write(1, b"R")

        _monitor(offer, host, adapter, armed=ready)
    finally:
        for deployment in (backend, adapter):
            if deployment is not None and deployment._engine_reader is not None:
                deployment._engine_reader.close()


def arm_settlement(store, run_id, host, execution, *, adapter=None, worker=None):
    """Require an acknowledged independent observer before releasing user work."""
    import fcntl

    submission = execution["submission_id"]
    _, job = host._original_job(submission)
    path = Path(store).resolve()
    offer = {"store": str(path), "ledger": _inode(path / "experiments.sqlite3"), "run": run_id,
             "execution": execution["execution_id"], "digest": execution["request_digest"],
             "container": execution["backend_execution_id"], "deadline": execution["request"]["hard_deadline"],
             "started": job["native"]["State"]["StartedAt"], "config": host.backend.config,
             "adapter": None if adapter is None else {"execution": adapter.execution_id, "config": adapter.backend.config,
                                                       "lock": _inode(adapter.state_dir / ".host.lock")}}
    if (adapter is not None and type(worker) is DockerExecutionBackend and worker.config.get("native_engine_reads")
            and worker.config.get("hard_wall_time") and not worker.config.get("meter_execution_count")
            and worker.backend_id not in (adapter.backend.backend_id, host.backend.backend_id)):
        offer["adapter"]["worker"] = {"config": worker.config, "backend_id": worker.backend_id}
    payload = encode_json(offer, max_bytes=_MAX_BYTES)
    lock = host.store.lock_file(submission, "settler")
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if os.pread(fd, 256, 0) != request_digest(offer).encode():
                raise SubmissionConflict("An incompatible or unarmed completion monitor owns this run.") from None
            return
        os.ftruncate(fd, 0)
        root = str(Path(__file__).resolve().parent.parent)
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", _CHILD, root, str(fd)],
            pass_fds=(fd,), close_fds=True, start_new_session=True, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=child.wait, daemon=True).start()
        with child.stdout, child.stdin:
            child.stdin.write(payload)
            child.stdin.close()
            wait = max(0, min(5, offer["deadline"] - time.time()))
            if (not select.select([child.stdout], [], [], wait)[0] or child.stdout.read(1) != b"R"
                    or os.pread(fd, 256, 0) != request_digest(offer).encode()):
                raise SubmissionConflict("Completion monitor did not acknowledge the original guarded execution.")
    finally:
        os.close(fd)
