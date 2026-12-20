"""Trusted coordinator observations of actual execution use, not native clocks."""

import json

from ._evaluation_executions import _read_execution, _record_execution_use
from ._evaluation_measurements import _execution_use_rows, _get_measurement
from ._evaluation_records import _guard
from ._evaluation_store import IdentityConflict, finite_time, json_copy, read_json, record_issue, text
from ._experiment_store import database, transaction


def observe_execution_use(store, measurement_ids, execution_id, *, finished=False, include_measurement=True):
    """Begin/recover one M2 use per measurement, or explicitly end that use.

    The caller invokes begin when its controller actually starts using a prepared
    execution, before dispatch; after a crash the first saved boundary survives.
    finished=True means the caller observed the end of that use. This helper
    never infers completion from BackendStatus, BackendResult or their timestamps.
    Later result retrieval can continue independently of this interval.

    This is a trusted internal coordinator operation: the measurements' existing
    system registrations supply their coordinator identities. It supplies no
    public authorization and requires explicit measurement execution links.
    A write transaction serializes begin/end with each other and with raw record
    ingestion, giving each new observation one current position/wall-time cut.
    system_time is null; no prior Adapter clock is promoted to a fresh reading.
    """
    measurement_ids = json_copy(measurement_ids)
    text(execution_id, "execution_id")
    if (not isinstance(measurement_ids, list) or any(not isinstance(item, str) or not item for item in measurement_ids)
        or len(set(measurement_ids)) != len(measurement_ids)):
        raise ValueError("measurement_ids must be distinct known measurement identities.")
    if type(finished) is not bool:
        raise ValueError("finished must be an explicit boolean observation.")
    conflict = None
    result = []
    with database(store) as db, transaction(db):
        execution = _read_execution(db, execution_id)
        observations = []
        for identity in measurement_ids:
            measurement = _get_measurement(db, identity)
            if {"kind": "measurement", "id": identity} not in execution["links"]:
                raise ValueError("Actual use requires the execution's explicit measurement link.")
            system = db.execute("SELECT * FROM evaluation_systems WHERE system_id=?", (measurement["system_id"],)).fetchone()
            _guard(db, system["coordinator_id"], measurement["system_id"])
            previous = _execution_use_rows(db, identity, execution_id=execution_id).fetchmany(2)
            if len(previous) > 1:
                raise ValueError("The M2 controller requires one original execution-use interval per measurement.")
            original = json.loads(previous[0]["use_json"]) if previous else None
            if finished and original is None:
                raise ValueError("Actual use end requires its original recorded start; no start can be inferred.")
            if original is not None and (not finished or "end" in original):
                observations.append((measurement, system, original["start"], original.get("end"), None))
                continue
            timestamp = finite_time()
            if timestamp < json.loads(system["boundary_json"])["wall_time"]:
                raise ValueError("Current coordinator wall time precedes its known system boundary.")
            boundary = {"position": system["last_position"], "wall_time": timestamp, "system_time": None}
            observations.append((measurement, system, boundary if original is None else original["start"],
                                 boundary if finished else None, timestamp))
        db.execute("SAVEPOINT execution_use_batch")
        for measurement, system, start, end, timestamp in observations:
            value, conflict = _record_execution_use(db, measurement["measurement_id"], execution_id,
                start=start, end=end, coordinator_id=system["coordinator_id"], at=timestamp,
                include_measurement=include_measurement, verified_execution=execution)
            if conflict:
                # The record API commits conflict evidence instead of raising
                # inside its transaction. Undo ALL earlier use mutations in this
                # batch, then retain that evidence outside the batch savepoint.
                issue = db.execute("SELECT * FROM evaluation_evidence_issues WHERE issue_id=?", (conflict.issue_id,)).fetchone()
                evidence = read_json(db, issue["evidence_blob"])
                db.execute("ROLLBACK TO execution_use_batch")
                db.execute("RELEASE execution_use_batch")
                identifier = record_issue(db, issue["kind"], evidence, evaluation_run_id=issue["evaluation_run_id"],
                                          system_id=issue["system_id"], sender_id=issue["sender_id"])
                conflict = IdentityConflict(str(conflict), issue_id=identifier)
                result = []
                break
            if include_measurement:
                result.append(value)
        else:
            db.execute("RELEASE execution_use_batch")
    if conflict:
        raise conflict
    return result
