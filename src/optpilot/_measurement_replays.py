"""Capture from a running SimCraft world and archive only committed full measurements."""
from __future__ import annotations

from contextlib import closing
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

from ._experiment_store import database, read_database, transaction
from .simcraft import _digest, _copy


MAX_COMPRESSED = 40 * 1024 * 1024
MAX_RAW = 160 * 1024 * 1024


class Capture:
    """Per-world state. Capture a controller's actual requests, including synchronous decisions."""

    def __init__(self, source, directory, initial, instance):
        self.source = source
        self.directory = directory
        self.instance = instance
        self.viewer = source.REPLAY_VIEWER
        self.seed = source.replay_seed(_copy(initial))
        if not isinstance(self.viewer, str) or not self.viewer or len(self.viewer) > 240:
            raise ValueError("Invalid replay viewer")
        if self.seed is not None and (type(self.seed) not in (str, int) or not str(self.seed)
                                      or len(str(self.seed)) > 256):
            raise ValueError("Invalid replay seed")
        self.decisions = []
        self.events = []
        self.runtime, self.recorder = source.start_capture(_copy(initial), external=True)

    def decide(self, at, request, action):
        observation = _copy(request["data"])
        self.decisions.append({"at": at, "operation": request["operation"], "observation": observation,
                               "observation_sha256": _digest(observation), "action": _copy(action)})

    def record(self, state, outputs):
        for _, message in outputs:
            if message["type"] == "event":
                self.events.append({"event": message["event"], "data": _copy(message["data"])})
        if not state["done"]:
            return
        # Never start another world here. The trace has to come from the coordinator we just advanced.
        trace = self.source.finish_capture(self.runtime, self.recorder)
        if not isinstance(trace, (dict, list)) or not trace:
            raise ValueError("Expected a non-empty simulation trace")
        header = {"format": "optpilot.measurement-trace.v1", "world": self.instance,
                  "viewer": self.viewer, "horizon": state["clock"],
                  "seed": str(self.seed) if self.seed is not None else None}
        record = dict(header, initial=state["initial"], trace=trace, decisions=self.decisions, events=self.events)
        data = json.dumps(record, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > MAX_RAW:
            raise ValueError("Simulation trace exceeds the playback size bound")
        payload = gzip.compress(data, compresslevel=3, mtime=0)
        if len(payload) > MAX_COMPRESSED:
            raise ValueError("Compressed simulation trace exceeds the playback size bound")
        digest = sha256(payload).hexdigest()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        Path(tmp.name).replace(self.directory / digest)
        # The callback transaction commits this handle along with the final world state.
        state["measurement_trace"] = dict(header, sha256=digest, bytes=len(payload))


def archive_traces(store, run_id, provider):
    """Join the committed provider session to the exact admitted connection before sealing."""
    folder = provider / "traces"
    if not folder.is_dir() or folder.is_symlink():
        return
    with read_database(store) as db:
        pending = db.execute("""
            SELECT m.measurement_id, m.connection_id, m.start_json, m.end_json, c.system_id,
                   m.task_instance_version, m.candidate_version, c.environment_version, r.evaluation_version
            FROM evaluation_measurements m JOIN evaluation_connections c
              ON m.connection_id=c.connection_id AND c.evaluation_run_id=m.evaluation_run_id
            JOIN evaluation_runs r ON r.id=m.evaluation_run_id
            WHERE m.evaluation_run_id=? AND m.status='completed' AND r.sealed_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM measurement_replays t WHERE t.measurement_id=m.measurement_id)
        """, (run_id,)).fetchall()
    if not pending:
        return
    path = provider / "callback.sqlite3"
    if path.is_symlink() or not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as journal:
        for row in pending:
            session = journal.execute("""SELECT m.state FROM sessions s JOIN models m USING(connection_id)
                WHERE s.system_id=? AND s.connection_id=?""", (row["system_id"], row["connection_id"])).fetchone()
            if not session:
                continue
            state = json.loads(session[0])
            info = state.get("measurement_trace")
            # Never present a complete world as a partial measurement.
            if (not info or not state["done"] or json.loads(row["start_json"])["system_time"] != 0
                    or json.loads(row["end_json"])["system_time"] != state["clock"]
                    or state["clock"] != info["horizon"] or state["instance"] != info["world"]):
                continue
            digest = info["sha256"]
            if not re.fullmatch("[a-f0-9]{64}", digest):
                raise ValueError("Invalid trace identifier")
            file = folder / digest
            if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_COMPRESSED:
                raise ValueError("Missing or invalid committed simulation trace")
            payload = file.read_bytes()
            if len(payload) != info["bytes"] or sha256(payload).hexdigest() != digest:
                raise ValueError("Committed simulation trace has changed")
            metadata = json.dumps(dict(info, run_id=run_id, **dict(row)), ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":"), allow_nan=False)
            with database(store) as db, transaction(db):
                db.execute("""INSERT INTO measurement_replays(measurement_id, metadata, digest, payload)
                    SELECT ?, ?, ?, ? WHERE EXISTS(SELECT 1 FROM evaluation_runs WHERE id=? AND sealed_at IS NULL)
                    ON CONFLICT(measurement_id) DO NOTHING""",
                    (row["measurement_id"], metadata, sha256(metadata.encode()).hexdigest(), payload, run_id))
