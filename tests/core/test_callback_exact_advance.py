"""Exact callback clocks stop at a committed prefix and resume by identity."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
import time
from uuid import uuid4

from optpilot.sdk.callback_adapter import CallbackAdapter


INTERFACE = {
    "operations": {"load": {
        "call_mode": "on_request",
        "arguments_schema": {"type": "null"},
        "result_schema": {"type": "null"},
        "request_data_schema": {"type": "null"},
    }},
    "events": {},
}


class Model:
    def initialize(self, initial, emit):
        return {"now": 0.0, "request_pending": True}

    def system_time(self, state):
        return state["now"]

    def advance(self, state, until, emit):
        raise AssertionError("Exact system-clock advance should use advance_exact.")

    def advance_exact(self, state, target, emit):
        if state["request_pending"]:
            state["request_pending"] = False
            emit({"type": "operation_requested", "operation": "load", "request_id": "load-1", "data": None})
            return []
        state["now"] = target
        return []


class CallbackExactAdvanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.adapter = CallbackAdapter(Path(self.temporary.name), deployment={"model": "exact-clock"},
            coordinator_id="coordinator", interface=INTERFACE, initialization_schema={"type": "null"},
            config={}, model=Model())
        self.counter = 0
        self.cursor = None

    def call(self, method, params, identity=None):
        self.counter += 1
        return self.adapter.dispatcher.dispatch({"id": identity or f"request-{self.counter}",
                                                 "method": method, "params": params})

    def poll(self, connection):
        return self.call("poll", {"connection_id": connection, "after": self.cursor, "limit": 100})["value"]

    def ack(self, connection, polled):
        messages = self.adapter.outbox_prefix(connection, cursor=polled["cursor"])
        receipt = {"receipt_id": "receipt-" + uuid4().hex, "provider_id": self.adapter.provider_id,
            "system_id": self.session["system_id"], "connection_id": connection, "cursor": polled["cursor"],
            "boundary": {"position": len(messages), "wall_time": time.time(), "system_time": None},
            "messages": [{**{key: message[key] for key in ("message_id", "sender_id", "sequence")},
                          "position": index} for index, message in enumerate(messages, 1)]}
        self.assertEqual(self.adapter.acknowledge(receipt), receipt)
        self.cursor = polled["cursor"]

    def test_partial_request_prefix_and_exact_target_resume(self):
        description = self.call("describe", None)
        self.assertEqual(description["outcome"], "ok")
        self.assertIn("exact_system_clock", description["value"]["extensions"])
        opened = self.call("open", {"mode": "create", "config": {}, "initial": None, "events": []})
        self.assertEqual(opened["outcome"], "ok", opened)
        self.session = opened["value"]
        connection = self.session["connection_id"]
        until = {"from_system_time": 0.0, "to_system_time": 1.0}

        partial = self.call("advance", {"connection_id": connection, "until": until}, "partial")
        self.assertEqual(partial["outcome"], "unconfirmed", partial)
        polled = self.poll(connection)
        self.assertEqual([item["payload"]["type"] for item in polled["messages"]], ["operation_requested"])
        self.assertEqual(polled["boundary"]["system_time"], 0.0)
        self.ack(connection, polled)
        confirmed_partial = self.call("advance", {"connection_id": connection, "until": until}, "partial")
        self.assertEqual(confirmed_partial["outcome"], "ok", confirmed_partial)
        self.assertEqual(confirmed_partial["value"]["system_time"], 0.0)

        next_until = {"from_system_time": 0.0, "to_system_time": 1.0}
        target = self.call("advance", {"connection_id": connection, "until": next_until}, "target")
        self.assertEqual(target["outcome"], "unconfirmed", target)
        empty = self.poll(connection)
        self.assertEqual(empty["messages"], [])
        self.assertEqual(empty["boundary"]["system_time"], 1.0)
        self.ack(connection, empty)
        confirmed_target = self.call("advance", {"connection_id": connection, "until": next_until}, "target")
        self.assertEqual(confirmed_target["outcome"], "ok", confirmed_target)
        self.assertEqual(confirmed_target["value"]["system_time"], 1.0)

    def test_exact_advance_rejects_wrong_start_and_rolls_back_model(self):
        opened = self.call("open", {"mode": "create", "config": {}, "initial": None, "events": []})
        connection = opened["value"]["connection_id"]
        result = self.call("advance", {"connection_id": connection, "until": {
            "from_system_time": 0.5, "to_system_time": 1.0}}, "wrong-start")
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(self.poll(connection)["messages"], [])
        valid = self.call("advance", {"connection_id": connection, "until": {
            "from_system_time": 0.0, "to_system_time": 1.0}}, "valid")
        self.assertEqual(valid["outcome"], "unconfirmed")
