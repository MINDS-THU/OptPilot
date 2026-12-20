"""Read the recorded event window for one fixed evaluation measurement."""

import json

from ._evaluation_records import _boundary, _is_callback_binding
from ._evaluation_store import fixed_definition, read_json, text
from ._experiment_store import encode, read_database
from .evaluation_queries import _evaluation_report


_MAX_EVENTS = 500
_MAX_BYTES = 256 * 1024


def _unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def _report_assignment(report, identity):
    matches = [row for row in report["rows"] if identity in row["measurement_ids"]
               or any(identity in score["measurement_ids"] for score in row["scores"])]
    if len(matches) != 1:
        raise ValueError("Measurement must belong to exactly one assignment in the fixed report.")
    return matches[0]


def evaluation_measurement_playback(store, evaluation_version, evaluation_run_id, *, revision, measurement_id):
    """Return a bounded timeline from an authorized report assignment and completed measurement.

    Boundaries are the saved Core positions and clocks. The selected window is
    start-exclusive and end-inclusive. Model frames are distinct evidence and
    are not generated from these events. No simulation or provider is started.
    """
    text(measurement_id, "measurement_id")
    with read_database(store) as db:
        response = _evaluation_report(db, evaluation_version, evaluation_run_id, revision=revision)
        if response["status"] == "too_large":
            return _unavailable("too_large")
        report = response["report"]
        assignment = _report_assignment(report, measurement_id)
        row = db.execute("""
            SELECT m.status,m.participant,m.task_instance_version,m.candidate_version,m.start_json,m.end_json,
                   c.environment_version,c.system_id,c.resolution_json,c.events_json,
                   s.last_position,p.sender_id
            FROM evaluation_measurements m
            JOIN evaluation_connections c ON c.connection_id=m.connection_id
                 AND c.evaluation_run_id=m.evaluation_run_id
            JOIN evaluation_systems s ON s.system_id=c.system_id
            LEFT JOIN evaluation_callback_stream_connections p ON p.connection_id=c.connection_id
            WHERE m.measurement_id=? AND m.evaluation_run_id=?
        """, (measurement_id, evaluation_run_id)).fetchone()
        if (row is None or row["participant"] != assignment["participant"]
                or row["task_instance_version"] != assignment["instance"]
                or row["candidate_version"] not in assignment["candidates"]):
            raise ValueError("Measurement does not match the report assignment.")
        if row["status"] != "completed" or row["start_json"] is None or row["end_json"] is None:
            return _unavailable("measurement_incomplete")

        start, end = (json.loads(row[key]) for key in ("start_json", "end_json"))
        _boundary(start)
        _boundary(end)
        if (start["position"] > end["position"] or end["position"] > row["last_position"]
                or start["wall_time"] > end["wall_time"]
                or (start["system_time"] is not None and end["system_time"] is not None
                    and start["system_time"] > end["system_time"])):
            raise ValueError("Invalid measurement playback boundaries.")

        binding = json.loads(row["resolution_json"])
        if not _is_callback_binding(binding):
            return _unavailable("unsupported_environment")
        deployment = binding["deployment"]
        interpreter = deployment.get("interpreter")
        dependencies = interpreter.get("dependencies") if isinstance(interpreter, dict) else None
        if not isinstance(dependencies, dict) or not dependencies.get("simcraft-worlds"):
            return _unavailable("unsupported_environment")

        environment_ref = row["environment_version"]
        environment = fixed_definition(db, environment_ref, "Environment")["spec"]
        deployed_ref = deployment.get("environment_version")
        if deployment.get("program") != environment["implementation"]:
            raise ValueError("Saved simulation deployment does not match its fixed Environment.")
        if deployed_ref != environment_ref:
            # A connected Environment uses the original system's deployment
            # while retaining its own immutable stream and Environment ref.
            original = db.execute("""
                SELECT 1 FROM evaluation_connections
                WHERE system_id=? AND environment_version=? AND resolution_json=?
            """, (row["system_id"], deployed_ref, row["resolution_json"])).fetchone()
            if environment["mode"] != "connect" or original is None:
                raise ValueError("Saved simulation deployment does not match its original system.")
            creator = fixed_definition(db, deployed_ref, "Environment")["spec"]
            if (creator["mode"] != "create" or creator["implementation"] != environment["implementation"]
                    or creator["environment_interface"] != environment["environment_interface"]):
                raise ValueError("Saved connection differs from its creating Environment.")
        interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
        events = json.loads(row["events_json"])
        if not row["sender_id"] or not events:
            return _unavailable("no_events")
        if not isinstance(events, list) or any(name not in interface["events"] for name in events):
            raise ValueError("Saved event subscription does not match its fixed EnvironmentInterface.")

        stream = db.execute("""
            SELECT s.system_id,s.environment_version,c.resolution_json
            FROM evaluation_message_streams s
            JOIN evaluation_connections c ON c.connection_id=s.registration_connection_id
                 AND c.system_id=s.system_id AND c.environment_version=s.environment_version
            WHERE s.sender_id=?
        """, (row["sender_id"],)).fetchone()
        if (stream is None or stream["system_id"] != row["system_id"]
                or json.loads(stream["resolution_json"]).get("provider_id") != binding.get("provider_id")
                or not binding.get("provider_id")
                or (environment["mode"] == "create" and stream["environment_version"] != environment_ref)):
            raise ValueError("Saved callback stream does not match the measurement's provider and system.")

        return _timeline(db, row, events, measurement_id, start, end, scene_environment_version=deployed_ref)


def _timeline(db, row, event_names, measurement_id, start, end, *, scene_environment_version):
    system = row["system_id"]
    for issue in db.execute("""
        SELECT evidence_blob FROM evaluation_evidence_issues WHERE system_id=? AND kind='poll_gap'
    """, (system,)):
        evidence = read_json(db, issue["evidence_blob"])
        boundary = evidence["ingestion_boundary"]
        if (boundary["position"] <= end["position"] and boundary["wall_time"] <= end["wall_time"]
                and (boundary["position"] > start["position"] or boundary["wall_time"] > start["wall_time"])
                and any(name in event_names for name in evidence["events"])
                and db.execute("""
                    SELECT 1 FROM evaluation_callback_stream_connections
                    WHERE connection_id=? AND sender_id=?
                """, (evidence["connection_id"], row["sender_id"])).fetchone()):
            return _unavailable("event_gap")

    entries = []
    bytes_left = _MAX_BYTES
    records = db.execute("""
        SELECT r.*,length(b.bytes) AS size
        FROM evaluation_message_records r
        LEFT JOIN blobs b ON b.id=r.envelope_blob
        WHERE r.system_id=? AND r.sender_id=? AND r.payload_type='event'
          AND r.position>? AND r.position<=? AND r.wall_time>=? AND r.wall_time<=?
        ORDER BY r.position LIMIT ?
    """, (system, row["sender_id"], start["position"], end["position"], start["wall_time"], end["wall_time"],
          _MAX_EVENTS + 1))
    for index, record in enumerate(records):
        if record["size"] is None:
            raise ValueError("Saved event content is missing.")
        bytes_left -= record["size"]
        if bytes_left < 0 or index >= _MAX_EVENTS:
            return _unavailable("too_large")
        envelope = read_json(db, record["envelope_blob"])
        payload = envelope["payload"]
        if (any(envelope[key] != record[key] for key in ("message_id", "sender_id", "system_id", "sequence"))
                or payload["type"] != "event"):
            raise ValueError("Saved event envelope does not match its ledger identity.")
        if payload["event"] not in event_names:
            continue
        entries.append({
            "record_id": record["record_id"], "position": record["position"],
            "system_time": envelope["system_time"], "name": payload["event"], "data": payload["data"],
        })
    if not entries:
        return _unavailable("no_events")
    value = {
        "measurement_id": measurement_id, "environment_version": row["environment_version"],
        "system_id": system, "start": start, "end": end, "events": entries,
    }
    if scene_environment_version != row["environment_version"]:
        value["scene_environment_version"] = scene_environment_version
    if len(encode(value).encode("utf-8")) > _MAX_BYTES:
        return _unavailable("too_large")
    return {"status": "available", "playback": value}


def evaluation_measurement_rerun_preview(store, evaluation_version, evaluation_run_id, *, revision, measurement_id):
    """Read a sealed report and review a provably fresh SimCraft start without executing anything."""
    from ._evaluation_measurement_rerun import preview

    return preview(store, evaluation_version, evaluation_run_id, revision=revision, measurement_id=measurement_id)


def evaluation_measurement_rerun_materialize(store, evaluation_version, evaluation_run_id, *, revision, measurement_id,
                                             expected_plan_id, state_dir):
    """Pin a reviewed measurement in a new Evaluation for local deployment and launch."""
    from ._evaluation_measurement_rerun import materialize

    return materialize(store, evaluation_version, evaluation_run_id, revision=revision, measurement_id=measurement_id,
                       expected_plan_id=expected_plan_id, state_dir=state_dir)
