"""Real Candidate exercises status, cancellation and authorized channel replay."""

import os
import sys

sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
from candidate import Channel


class ReplayInput:
    """Observe an exact original wire line before the SDK skips its duplicate."""

    def __init__(self, source):
        self.source = source
        self.last_line = None
        self.expected_replay = None
        self.on_replay = None

    def readline(self, limit):
        line = self.source.readline(limit)
        self.last_line = line
        if self.expected_replay is not None and line == self.expected_replay:
            self.expected_replay = None
            self.on_replay()
        return line


inputs = ReplayInput(sys.stdin.buffer)
channel = Channel("/work/messages.sqlite3", stdin=inputs)
observations, calls = {}, {}
measurement = None
speed_confirmed = False
speed_query_sent = False
speed_queried = False
j18_sent = False
j18_query_sent = False
j17_sent = False
cancel_confirmed = False


def send(payload, identity):
    return channel.send(payload, message_id=identity)


def dispatch(job, machine):
    send({"type": "submit_value", "submission_id": "dispatch-" + job, "measurement_id": measurement,
          "decision": "dispatching", "operation": "dispatch", "value": {"machine": machine},
          "reply_handle": observations[job]["reply_handle"]}, "dispatch-" + job)


def release_j17():
    global j17_sent
    dispatch("J17", "M1")
    j17_sent = True


while True:
    envelope = channel.receive()
    if envelope is None:
        raise RuntimeError("Candidate channel ended before measurement_ended.")
    message = envelope["payload"]
    if message["type"] == "measurement_started":
        measurement = message["measurement_id"]
        send({"type": "submit_value", "submission_id": "speed", "measurement_id": measurement,
              "decision": "speed", "operation": "set_speed", "value": {"machine": "M1", "speed": 2}}, "speed")
    elif message["type"] == "observation":
        if message["measurement_id"] != measurement or message["available"] is not True:
            raise ValueError("No authorized observation for this measurement.")
        if set(message["data"]) != {"job", "temperature"}:
            raise ValueError("Observation contains undeclared information.")
        observations[message["data"]["job"]] = message
    elif message["type"] == "submission_received":
        calls[message["submission_id"]] = message["call_id"]
    elif message["type"] == "call_feedback" and message["call_id"] == calls.get("speed") and message["category"] == "terminal":
        if message["status"] != "succeeded" or message["uncertainty"] or message["result_status"] != "available":
            raise RuntimeError("Proactive speed change did not succeed.")
        speed_confirmed = True
    elif message["type"] == "call_feedback" and message["call_id"] == calls.get("dispatch-J18"):
        # The submission receipt only allocates a Core identity. Wait for the
        # actual dispatch before checking its running cancellation interval.
        if message["status"] == "running" and message["uncertainty"] is False and not j18_query_sent:
            send({"type": "query_call", "query_id": "before-cancel", "call_id": message["call_id"]}, "query-before-cancel")
            j18_query_sent = True
    elif message["type"] == "call_query":
        if set(message) != {"type", "query_id", "call_id", "status", "uncertainty", "result_status"}:
            raise ValueError("Status query exposed business data.")
        if message["uncertainty"]:
            raise RuntimeError("Expected a confirmed native call status.")
        if message["query_id"] == "completed-speed":
            if message["call_id"] != calls["speed"] or message["status"] != "succeeded" or message["result_status"] != "available":
                raise RuntimeError("Completed call was not queried.")
            speed_queried = True
        elif message["query_id"] in ("before-cancel", "after-cancel"):
            if message["call_id"] != calls["dispatch-J18"] or message["status"] != "running" or message["result_status"] != "pending":
                raise RuntimeError("A cancellation receipt was confused with actual termination.")
            if message["query_id"] == "before-cancel":
                send({"type": "cancel_call", "cancel_id": "stop-J18", "call_id": calls["dispatch-J18"]}, "cancel-J18")
            else:
                if not cancel_confirmed:
                    raise RuntimeError("Cancellation query arrived before its receipt.")
                # J18's request is already closed. Resume must filter that old
                # observation, preserve original message identities, and avoid
                # re-running this application's already handled messages.
                # The original after-cancel reply has already passed SDK
                # validation. Hold J17 until its exact wire bytes are replayed.
                # The SDK then skips that duplicate as usual.
                inputs.expected_replay = inputs.last_line
                inputs.on_replay = release_j17
                send({"type": "resume", "after_sequence": 0}, "resume-original-channel")
        else:
            raise RuntimeError("Unexpected query response.")
    elif message["type"] == "cancel_received":
        if message != {"type": "cancel_received", "cancel_id": "stop-J18", "call_id": calls["dispatch-J18"], "accepted": True}:
            raise RuntimeError("Original cancellation was not accepted.")
        cancel_confirmed = True
        # A new wire message retries the same business cancellation identity.
        send({"type": "cancel_call", "cancel_id": "stop-J18", "call_id": calls["dispatch-J18"]}, "cancel-J18-retry")
        send({"type": "query_call", "query_id": "after-cancel", "call_id": calls["dispatch-J18"]}, "query-after-cancel")
    elif message["type"] == "interface_error":
        raise RuntimeError("Core rejected a Candidate message: " + message["code"])
    elif message["type"] == "measurement_ended":
        if message["reason"] != "procedure" or not j17_sent:
            raise RuntimeError("Measurement ended before the service sequence completed.")
        break
    if speed_confirmed and not speed_query_sent:
        send({"type": "query_call", "query_id": "completed-speed", "call_id": calls["speed"]}, "query-completed-speed")
        speed_query_sent = True
    if speed_queried and len(observations) == 2 and not j18_sent:
        # Holding J17's answer also keeps the procedure from advancing time
        # while the Candidate observes the accepted-but-not-stopped interval.
        dispatch("J18", "M2")
        j18_sent = True
