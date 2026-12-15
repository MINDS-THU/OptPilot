"""Callback native event identities resolve to each recipient's own messages."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from optpilot.sdk.callback_adapter import CallbackAdapter


INTERFACE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1"
                        / "source-references" / "interface.json").read_text())


class Model:
    def __init__(self, events):
        self.events = events

    def initialize(self, initial, emit):
        for event in self.events:
            emit(deepcopy(event))
        return {"now": 0}

    def system_time(self, state):
        return state["now"]


class CallbackSourceReferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)

    def adapter(self, name, events):
        return CallbackAdapter(self.path / name, deployment={"model": "source-reference-fixture"},
            coordinator_id="coordinator", interface=INTERFACE, initialization_schema={"type": "null"},
            config={}, model=Model(events))

    def open(self, adapter, identity, *, mode="create", config=None):
        return adapter.dispatcher.dispatch({"id": identity, "method": "open", "params": {
            "mode": mode, "config": {} if config is None else config, "initial": None,
            "events": ["vehicle_arrived", "cargo_loaded"]}})

    def poll(self, adapter, identity, connection):
        return adapter.dispatcher.dispatch({"id": identity, "method": "poll", "params": {
            "connection_id": connection, "after": None, "limit": 100}})["value"]["messages"]

    def test_references_use_prior_native_events_and_recipient_specific_ids(self):
        events = [
            {"type": "event", "event": "vehicle_arrived", "data": {"arrival_id": "arrival-1", "vehicle": "V1"}},
            {"type": "event", "event": "cargo_loaded", "data": {"cargo": "C1", "arrival_ids": ["arrival-1"]}},
        ]
        adapter = self.adapter("shared", events)
        opened = self.open(adapter, "create")
        self.assertEqual(opened["outcome"], "ok", opened)
        creator = opened["value"]["connection_id"]
        creator_messages = self.poll(adapter, "creator-poll", creator)
        arrival, cargo = creator_messages
        self.assertEqual(cargo["payload"]["data"], {"cargo": "C1", "arrival_message_ids": [arrival["message_id"]]})
        creator_metadata = adapter.source_metadata(creator, [arrival["message_id"], cargo["message_id"]])
        self.assertEqual(creator_metadata["messages"][1]["source"]["payload"]["data"]["arrival_ids"], ["arrival-1"])
        self.assertEqual(creator_metadata["messages"][1]["source"]["resolved_references"], [{
            "message_ids_field": "arrival_message_ids", "source_ids_field": "arrival_ids",
            "source_event": "vehicle_arrived", "identity_field": "arrival_id",
            "source_ids": ["arrival-1"], "message_ids": [arrival["message_id"]],
        }])

        connected = self.open(adapter, "connect", mode="connect", config={"system_id": opened["value"]["system_id"]})
        self.assertEqual(connected["outcome"], "ok", connected)
        peer = connected["value"]["connection_id"]
        peer_messages = self.poll(adapter, "peer-poll", peer)
        self.assertEqual(peer_messages[1]["payload"]["data"]["arrival_message_ids"], [peer_messages[0]["message_id"]])
        self.assertNotEqual(peer_messages[0]["message_id"], arrival["message_id"])
        peer_metadata = adapter.source_metadata(peer, [item["message_id"] for item in peer_messages])
        self.assertEqual(peer_metadata["messages"][1]["source"]["resolved_references"][0]["message_ids"],
                         [peer_messages[0]["message_id"]])

        restarted = CallbackAdapter(self.path / "shared", deployment={"model": "source-reference-fixture"},
            coordinator_id="coordinator", interface=INTERFACE, initialization_schema={"type": "null"},
            config={}, model=Model([]))
        self.assertEqual(self.poll(restarted, "peer-replay", peer), peer_messages)
        self.assertEqual(restarted.source_metadata(peer, [item["message_id"] for item in peer_messages]), peer_metadata)

    def test_missing_ambiguous_and_future_native_references_are_rejected(self):
        cases = {
            "missing": [{"type": "event", "event": "cargo_loaded", "data": {"cargo": "C1", "arrival_ids": ["missing"]}}],
            "ambiguous": [
                {"type": "event", "event": "vehicle_arrived", "data": {"arrival_id": "same", "vehicle": "V1"}},
                {"type": "event", "event": "vehicle_arrived", "data": {"arrival_id": "same", "vehicle": "V2"}},
                {"type": "event", "event": "cargo_loaded", "data": {"cargo": "C1", "arrival_ids": ["same"]}},
            ],
            "future": [
                {"type": "event", "event": "cargo_loaded", "data": {"cargo": "C1", "arrival_ids": ["later"]}},
                {"type": "event", "event": "vehicle_arrived", "data": {"arrival_id": "later", "vehicle": "V1"}},
            ],
        }
        for name, events in cases.items():
            with self.subTest(name=name):
                adapter = self.adapter(name, events)
                result = self.open(adapter, "open-" + name)
                self.assertEqual(result["outcome"], "rejected")
                with adapter.store.database() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
