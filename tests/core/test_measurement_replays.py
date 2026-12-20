"""Exercise native capture, restart, connection binding and rollback without running a worker."""
from contextlib import closing, nullcontext
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_trusted_simcraft as trusted
from optpilot import _measurement_replays as traces
from optpilot._experiment_store import database
from optpilot._simcraft_callback import SimCraftCallback


class MeasurementReplayTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.worlds = []
        model = trusted.queue()
        model.BINDING.update(event_sources={"done": "queue.finished"})
        model.finish.side_effect = lambda world: {"events": world.events}
        self.model = model
        self.finished = []
        sdk = SimpleNamespace(Coordinator=trusted.World, DecisionGateway=object)
        for item in (patch.dict("sys.modules", {"simcraft_worlds.workbench": sdk}),
                     patch("optpilot._simcraft_callback._check_external", side_effect=lambda runtime, *_: runtime)):
            item.start()
            self.addCleanup(item.stop)

    def start(self, initial, *, external):
        self.assertTrue(external)
        world = trusted.World(initial["depth"])
        self.worlds.append(world)
        return world, world.events

    def finish(self, world, recording):
        self.assertIs(recording, world.events)
        self.assertFalse(world.closed)
        self.finished.append(world)
        return {"frames": recording}

    def adapter(self, synchronous):
        adapter = SimCraftCallback(self.model)
        self.addCleanup(adapter.close)
        adapter.capture_source = SimpleNamespace(REPLAY_VIEWER="queue", replay_seed=lambda _: 0,
                                                 start_capture=self.start, finish_capture=self.finish)
        adapter.capture_directory = self.root / "traces"
        if synchronous:
            adapter.synchronous_decision = trusted.CallbackDecisions.choice
        return adapter

    choice = staticmethod(trusted.CallbackDecisions.choice)
    answer = trusted.CallbackDecisions.answer

    def run_world(self, *, restart=False, synchronous=True):
        adapter = self.adapter(synchronous)
        state = adapter.initialize({"depth": 3}, lambda _: None)
        self.answer(adapter, state)
        self.assertNotIn("measurement_trace", state)
        adapter.advance_exact(state, .75, lambda _: None)
        if restart:
            adapter.close()
            adapter = self.adapter(synchronous)
        while not state["done"]:
            if state["pending"]:
                self.answer(adapter, state)
            adapter.advance_exact(state, 2, lambda _: None)
        return state

    def test_synchronous_and_ordinary_decisions_survive_a_restart(self):
        for sync in (True, False):
            for restart in (True, False):
                start = len(self.worlds)
                state = self.run_world(restart=restart, synchronous=sync)
                self.assertEqual(len(self.worlds) - start, 1 + int(restart))
                self.assertIs(self.worlds[-1], self.finished[-1])
                header = state["measurement_trace"]
                data = (self.root / "traces" / header["sha256"]).read_bytes()
                self.assertEqual(sha256(data).hexdigest(), header["sha256"])
                record = json.loads(gzip.decompress(data))
                self.assertEqual(record["world"], state["instance"])
                self.assertEqual(record["seed"], "0")
                self.assertEqual([d["at"] for d in record["decisions"]], list(trusted.World.times))
                self.assertEqual([d["observation"]["depth"] for d in record["decisions"]], [3, 4, 6, 7, 9])
                self.assertEqual(record["trace"]["frames"], [e["data"] for e in record["events"]])
                self.assertEqual([e["data"]["count"] for e in record["events"]], [4, 6, 7, 9, 10])

    def test_only_committed_complete_connection_is_archived_once(self):
        state = self.run_world()
        with database(self.root / "real") as db:
            self.assertEqual("payload", db.execute("PRAGMA table_info(measurement_replays)").fetchall()[-1][1])
        with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(self.root / "callback.sqlite3")) as journal:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE evaluation_runs(id,evaluation_version,sealed_at);
                CREATE TABLE evaluation_measurements(measurement_id,evaluation_run_id,connection_id,status,start_json,
                    end_json,task_instance_version,candidate_version);
                CREATE TABLE evaluation_connections(evaluation_run_id,connection_id,environment_version,system_id);
                CREATE TABLE measurement_replays(measurement_id PRIMARY KEY,metadata,digest,payload);
                INSERT INTO evaluation_runs VALUES('r','eval',NULL);
                INSERT INTO evaluation_connections VALUES('r','c','env','s');
            """)
            journal.executescript("""
                CREATE TABLE sessions(connection_id,system_id);
                CREATE TABLE models(connection_id,state);
                INSERT INTO sessions VALUES('c','wrong-system');
            """)
            journal.execute("INSERT INTO models VALUES(?,?)", ("c", json.dumps(state)))
            journal.commit()
            for measurement, start in (("whole", 0), ("late", 1)):
                db.execute("INSERT INTO evaluation_measurements VALUES(?,?,?,?,?,?,?,?)",
                           (measurement, "r", "c", "completed", json.dumps({"system_time": start}),
                            json.dumps({"system_time": state["clock"]}), "instance", "candidate"))
            db.commit()
            with patch.object(traces, "database", side_effect=lambda _: nullcontext(db)), \
                    patch.object(traces, "read_database", side_effect=lambda _: nullcontext(db)):
                traces.archive_traces(None, "r", self.root)
                self.assertEqual(db.execute("SELECT count(*) FROM measurement_replays").fetchone()[0], 0)
                journal.execute("UPDATE sessions SET system_id='s'")
                journal.commit()
                path = self.root / "traces" / state["measurement_trace"]["sha256"]
                data = path.read_bytes()
                path.write_bytes(data + b"!")
                with self.assertRaises(ValueError):
                    traces.archive_traces(None, "r", self.root)
                self.assertEqual(db.execute("SELECT count(*) FROM measurement_replays").fetchone()[0], 0)
                path.write_bytes(data)
                for run in ("other", "r", "r"):
                    traces.archive_traces(None, run, self.root)
                row, = db.execute("SELECT * FROM measurement_replays")
                self.assertEqual(row["measurement_id"], "whole")
                self.assertEqual(row["payload"], data)
                self.assertEqual(json.loads(row["metadata"])["run_id"], "r")
                self.assertEqual(sha256(row["metadata"].encode()).hexdigest(), row["digest"])
