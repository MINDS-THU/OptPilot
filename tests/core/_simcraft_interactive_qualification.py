"""Run the generated bridge with the pinned SimCraft installation."""

import tempfile
from pathlib import Path
import unittest

from interactive import EVENT, INITIAL_SCHEMA, INTERFACE, OPERATION, InteractiveQueue
import test_callback_adapter as protocol
from optpilot.sdk.callback_adapter import CallbackAdapter


class InteractiveQueueQualification(unittest.TestCase):
    def test_recovers_original_replies_and_keeps_tick_order(self):
        class QueueProtocol(protocol.CallbackAdapterTest):
            def reopen(self):
                self.adapter = CallbackAdapter(
                    self.path, deployment={"model": "simcraft-queue"}, coordinator_id="queue",
                    interface=INTERFACE, initialization_schema=INITIAL_SCHEMA, config={}, model=InteractiveQueue(),
                )

        with tempfile.TemporaryDirectory() as directory:
            client = QueueProtocol()
            client.path, client.counter, client.positions = Path(directory), 0, {}
            client.reopen()
            client.session = client.call("open", {
                "mode": "create", "config": {}, "initial": {"arrivals": 6, "ticks": 4}, "events": [EVENT],
            }, "open")["value"]
            client.connection = client.session["connection_id"]
            client.control(True, 0, "grant")

            def messages(kind):
                return [message for message in client.poll()["messages"] if message["payload"]["type"] == kind]

            for tick, capacity in enumerate((1, 2, 1, 2)):
                request = messages("operation_requested")[-1]
                self.assertEqual(request["system_time"], tick if tick else None)
                request_id = request["payload"]["request_id"]
                call_id = "response-" + str(tick)
                reply = client.submit(call_id, OPERATION, capacity, request_id)
                self.assertEqual(reply["value"]["result"], capacity)
                client.reopen()
                self.assertEqual(client.submit(call_id, OPERATION, capacity, request_id), reply)
                self.assertEqual(client.advance("advance-" + str(tick), {
                    "from_system_time": tick, "to_system_time": 4,
                })["value"]["system_time"], tick + 1)
            self.assertEqual([request["system_time"] for request in messages("operation_requested")], [None, 1, 2, 3])
            self.assertEqual(len(messages("request_closed")), 4)
            self.assertEqual([event["system_time"] for event in messages("event")], [1, 2, 3, 4])
            self.assertEqual(messages("event")[-1]["payload"]["data"], {"completed": 6, "backlog": 0, "waiting": 10})
            client.control(False, 1, "revoke")
            self.assertTrue(client.call("close", {"connection_id": client.connection, "action": "terminate"})["value"]["terminated"])
