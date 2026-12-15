"""Qualification-only Callback teardown evidence, never a business success gate.

The caller holds the original controller lock and passes the original unpatched
CallbackAdapterHost.close. This observes that one call without changing its
shutdown order. An operator_close receipt says nothing about native container
absence or business correctness; those require independent audits.
"""

import hashlib
import json
from pathlib import Path
import time
import threading
from unittest.mock import patch

from optpilot._evaluation_lifecycle import _blockers
from optpilot._evaluation_store import get_run
from optpilot._experiment_store import read_database


FORMAT = "optpilot.callback-close-observation.v1"


class ReceiptPersistenceError(RuntimeError):
    """Close ran, but its final evidence must not be accepted by the caller."""

    def __init__(self, receipt):
        super().__init__("Callback close receipt could not be persisted; qualification remains unconfirmed.")
        self.receipt = receipt


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode()).hexdigest()


def _ordered(*values):
    return all(type(value) is int for value in values) and list(values) == sorted(values)


def ledger_preconditions(host, run_id):
    """Audit the original ledger snapshot; do not create, migrate or execute it."""
    blockers = []
    with read_database(host.store) as db:
        run = dict(get_run(db, run_id))
        lifecycle, _ = _blockers(db, run_id, settled=True)
        blockers.extend(lifecycle)
        if run["sealed_at"] is None or run["activity_ended_at"] is None:
            blockers.append({"path": "evaluation", "message": "Evaluation is not sealed and inactive."})
        if host.resolution["configuration"].get("run_id") != run_id:
            blockers.append({"path": "host", "message": "Host launch does not bind this Evaluation."})
        binding = {"provider_id": host.provider_id, "deployment": host.deployment}
        connections = []
        for row in db.execute("SELECT * FROM evaluation_connections"):
            same_host = json.loads(row["resolution_json"]) == binding
            if not same_host and row["evaluation_run_id"] != run_id:
                continue
            item = {key: row[key] for key in ("connection_id", "evaluation_run_id", "environment_version",
                    "system_id", "disconnected_at", "termination_confirmed_at")}
            item["same_host"] = same_host
            connections.append(item)
            if (not same_host or row["evaluation_run_id"] != run_id
                    or row["environment_version"] != host.environment_version
                    or row["disconnected_at"] is None or row["termination_confirmed_at"] is None):
                blockers.append({"path": "connections/" + row["connection_id"],
                                 "message": "Single-owner host connection is not fully terminated."})
        if not connections:
            blockers.append({"path": "connections", "message": "No original host connection evidence."})
        controls = [dict(row) for row in db.execute("""SELECT a.assignment_id,a.active,a.pending_journal_id
            FROM evaluation_control_assignments a JOIN evaluation_measurements m USING(measurement_id)
            WHERE m.evaluation_run_id=?""", (run_id,))]
        for row in controls:
            if row["active"] != 0 or row["pending_journal_id"] is not None:
                blockers.append({"path": "controls/" + row["assignment_id"], "message": "Control remains active or pending."})
        actors = [dict(row) for row in db.execute("""SELECT run_id,managed,activity_ended_at,state_json
            FROM evaluation_actors WHERE evaluation_run_id=?""", (run_id,))]
        result = {"store": str(Path(host.store).resolve()), "run_id": run_id,
                  "evaluation_version": run["evaluation_version"], "sealed_at": run["sealed_at"],
                  "activity_ended_at": run["activity_ended_at"], "binding_sha256": _digest(binding),
                  "connections": connections, "controls": controls, "actors": actors,
                  "lifecycle_audit": "all actors, calls, executions, results, requests, trials and controls",
                  "blockers": blockers, "ready": not blockers}
    result["snapshot_sha256"] = _digest(result)
    return result


def _state(host):
    process, peer, runtime = host.process, host._peer, host._runtime
    return {"pid": None if process is None else process.pid,
            "returncode": None if process is None else process.poll(),
            "process_present": process is not None,
            "host_closed": host._closed,
            "peer_closed": None if peer is None else peer.closed.is_set(),
            "pending_count": None if runtime is None else runtime.pending_count}


def classify_close(receipt):
    """Fail closed; 71 alone, a sealed flag alone, or post-hoc facts never pass."""
    reasons = []
    if receipt.get("format") != FORMAT:
        return {"classification": "unconfirmed", "reasons": ["observation format missing"]}
    before, after = receipt.get("before", {}), receipt.get("after", {})
    evidence = receipt.get("ledger_before", {})
    if (evidence.get("ready") is not True or evidence.get("blockers") != []
            or evidence.get("sealed_at") is None or evidence.get("activity_ended_at") is None
            or evidence.get("run_id") != receipt.get("run_id")):
        reasons.append("original Evaluation closure was not confirmed before close")
    snapshot = {key: value for key, value in evidence.items() if key != "snapshot_sha256"}
    if (evidence.get("snapshot_sha256") != _digest(snapshot) or not evidence.get("connections")
            or any(item.get("same_host") is not True or item.get("disconnected_at") is None
                   or item.get("termination_confirmed_at") is None
                   or item.get("evaluation_run_id") != receipt.get("run_id")
                   for item in evidence.get("connections", []))
            or any(item.get("active") != 0 or item.get("pending_journal_id") is not None
                   for item in evidence.get("controls", []))):
        reasons.append("original closure snapshot is incomplete or inconsistent")
    if (before.get("process_present") is not True or before.get("returncode") is not None
            or before.get("host_closed") is not False or before.get("peer_closed") is not False
            or before.get("pending_count") != 0):
        reasons.append("host was not alive, open and idle before close")
    if (receipt.get("close_returned") is not True or receipt.get("close_exception") is not None
            or receipt.get("observation_errors") != [] or receipt.get("forced_actions") != []):
        reasons.append("close did not complete normally with complete observation")
    waits = receipt.get("waits", [])
    code = after.get("returncode")
    if (not waits or any(item.get("exception") is not None for item in waits)
            or waits[-1].get("returncode") != code or type(code) is not int or code not in (0, 71)
            or after.get("host_closed") is not True or after.get("peer_closed") is not True
            or after.get("process_present") is not True or after.get("pid") != before.get("pid")):
        reasons.append("same host did not reach an allowed, waited terminal state")
    close_start, close_end = receipt.get("close_started_monotonic_ns"), receipt.get("close_ended_monotonic_ns")
    previous_wait_end = close_start
    for item in waits:
        if (item.get("returned") is not True or not _ordered(close_start, previous_wait_end,
                item.get("started_monotonic_ns"), item.get("ended_monotonic_ns"), close_end)):
            reasons.append("wait evidence is outside close or out of order")
        previous_wait_end = item.get("ended_monotonic_ns")
    if code == 71:
        peer_closes = [item for item in receipt.get("peer_closes", []) if item.get("operator_thread") is True]
        if (len(peer_closes) != 1 or peer_closes[0].get("before", {}).get("peer_closed") is not False
                or peer_closes[0].get("before", {}).get("returncode") is not None
                or peer_closes[0].get("exception") is not None
                or peer_closes[0].get("returned") is not True):
            reasons.append("owner-watch exit lacks an observed live peer close initiated by the operator")
        elif not waits or not _ordered(close_start, peer_closes[0].get("started_monotonic_ns"),
                peer_closes[0].get("ended_monotonic_ns"), waits[0].get("started_monotonic_ns"),
                waits[-1].get("ended_monotonic_ns"), close_end):
            reasons.append("operator peer close was not completed before wait within this close")
        elif any(item.get("operator_thread") is not True and not _ordered(
                peer_closes[0]["ended_monotonic_ns"], item.get("started_monotonic_ns"),
                item.get("ended_monotonic_ns"), close_end) for item in receipt.get("peer_closes", [])):
            reasons.append("another thread may have closed the private peer before the operator completed")
    stamps = [receipt.get(key) for key in ("started_monotonic_ns", "close_started_monotonic_ns",
                                         "close_ended_monotonic_ns", "ended_monotonic_ns")]
    if not _ordered(*stamps):
        reasons.append("close observation chronology is missing or invalid")
    return {"classification": "operator_close" if not reasons else "unconfirmed", "reasons": reasons}


def observe_close(host, original_close, *, run_id, persist, preconditions=ledger_preconditions):
    """Capture before evidence durably, call original close once, persist after.

    Evidence errors never suppress the original cleanup. Close exceptions retain
    their original type and propagate after a best-effort final receipt. A final
    persistence failure raises ReceiptPersistenceError after normal close and
    invalidates the in-memory receipt. Callers must require a normal observer
    return as well as a final persisted operator_close receipt; a file alone is
    insufficient if its writer failed. The
    observer neither invokes an extra wait nor sends any signal on its own.
    """
    receipt = {"format": FORMAT, "run_id": run_id, "state_dir": str(host.state_dir),
               "started_at": time.time(), "started_monotonic_ns": time.monotonic_ns(),
               "close_returned": False, "close_exception": None, "observation_errors": [],
               "waits": [], "peer_closes": [], "forced_actions": []}
    interrupts = []

    def observation_error(name, error):
        receipt["observation_errors"].append({"stage": name, "error": repr(error)})
        if not isinstance(error, Exception):
            interrupts.append(error)

    def observe(name, operation):
        try:
            return operation()
        except BaseException as error:
            observation_error(name, error)
            return None

    def save(*, final=False):
        saved = json.loads(json.dumps(receipt))
        try:
            persist(saved)
            return True
        except BaseException as error:
            observation_error("persist_final" if final else "persist_before", error)
            if final:
                receipt.update(classify_close(receipt))
                # A collector that retained its argument before failing must
                # not retain an accepted in-memory receipt either.
                saved.clear()
                saved.update(json.loads(json.dumps(receipt)))
                try:
                    persist(saved)
                except BaseException as retry_error:
                    if not isinstance(retry_error, Exception):
                        interrupts.append(retry_error)
                    pass
            return False

    receipt["ledger_before"] = observe("ledger_before", lambda: preconditions(host, run_id)) or {}
    receipt["before"] = observe("before", lambda: _state(host)) or {}
    runtime = host._runtime
    if runtime is not None:
        diagnostics = observe("diagnostics_before", lambda: runtime.diagnostics)
        if diagnostics is not None:
            receipt["diagnostics_before"] = {"bytes": len(diagnostics), "sha256": hashlib.sha256(diagnostics).hexdigest(),
                                               "text": diagnostics.decode("utf-8", errors="replace")}
    save()
    process, peer = host.process, host._peer
    operator_thread = threading.get_ident()

    def wrapper(name, original):
        def call(*args, **kwargs):
            event = {"started_monotonic_ns": time.monotonic_ns(), "exception": None}
            target = receipt["waits"] if name == "wait" else receipt["peer_closes"]
            target.append(event)
            if name == "peer_close":
                event["operator_thread"] = threading.get_ident() == operator_thread
                event["before"] = observe("before_peer_close", lambda: _state(host)) or {}
            try:
                value = original(*args, **kwargs)
                event["returned"] = True
                if name == "wait":
                    event["returncode"] = value
                return value
            except BaseException as error:
                event["exception"] = repr(error)
                raise
            finally:
                event["ended_monotonic_ns"] = time.monotonic_ns()
        return call

    def signal_wrapper(name, original):
        def call(*args, **kwargs):
            receipt["forced_actions"].append({"action": name, "at_monotonic_ns": time.monotonic_ns()})
            return original(*args, **kwargs)
        return call

    from contextlib import ExitStack
    receipt["close_started_monotonic_ns"] = time.monotonic_ns()
    patches = ExitStack()
    try:
        try:
            if process is not None:
                for name in ("wait", "terminate", "kill"):
                    original = getattr(process, name)
                    wrapped = wrapper(name, original) if name == "wait" else signal_wrapper(name, original)
                    patches.enter_context(patch.object(process, name, wrapped))
            if peer is not None:
                patches.enter_context(patch.object(peer, "close", wrapper("peer_close", peer.close)))
        except BaseException as error:
            observation_error("install_observer", error)
            observe("remove_partial_observer", patches.close)
        value = original_close(host)
        receipt["close_returned"] = True
        return value
    except BaseException as error:
        receipt["close_exception"] = repr(error)
        raise
    finally:
        observe("remove_observer", patches.close)
        receipt["close_ended_monotonic_ns"] = time.monotonic_ns()
        receipt["after"] = observe("after_wait", lambda: _state(host)) or {}
        if runtime is not None:
            diagnostics = observe("diagnostics_after", lambda: runtime.diagnostics)
            if diagnostics is not None:
                receipt["diagnostics_after"] = {"bytes": len(diagnostics), "sha256": hashlib.sha256(diagnostics).hexdigest(),
                                               "text": diagnostics.decode("utf-8", errors="replace")}
        receipt["ended_at"] = time.time()
        receipt["ended_monotonic_ns"] = time.monotonic_ns()
        receipt.update(classify_close(receipt))
        persisted = save(final=True)
        if receipt["close_exception"] is None:
            if interrupts:
                raise interrupts[0]
            if not persisted:
                raise ReceiptPersistenceError(receipt)
