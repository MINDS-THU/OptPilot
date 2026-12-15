"""Actual Candidate: dispatch two observed jobs and proactively adjust speed."""

import os
import sys

sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
from candidate import Channel


channel = Channel("/work/messages.sqlite3")
observations = {}
measurement = None
speed_call = None
speed_confirmed = False
replies_sent = False
while True:
    envelope = channel.receive()
    if envelope is None:
        raise RuntimeError("Candidate channel ended before measurement_ended.")
    message = envelope["payload"]
    if message["type"] == "measurement_started":
        measurement = message["measurement_id"]
        channel.send({"type": "submit_value", "submission_id": "speed", "measurement_id": measurement,
            "decision": "speed", "operation": "set_speed", "value": {"machine": "M1", "speed": 2}}, message_id="speed")
    elif message["type"] == "observation":
        if message["measurement_id"] != measurement or message["available"] is not True:
            raise ValueError("No authorized observation for this measurement.")
        data = message["data"]
        if set(data) != {"job", "temperature"}:
            raise ValueError("Observation contains undeclared information.")
        observations[data["job"]] = message
    elif message["type"] == "submission_received" and message["submission_id"] == "speed":
        speed_call = message["call_id"]
    elif message["type"] == "call_feedback" and message["call_id"] == speed_call and message["category"] == "terminal":
        if message["status"] != "succeeded" or message["uncertainty"] or message["result_status"] != "available":
            raise RuntimeError("Proactive speed change did not succeed.")
        speed_confirmed = True
    elif message["type"] == "interface_error":
        raise RuntimeError("Core rejected a Candidate message: " + message["code"])
    elif message["type"] == "measurement_ended":
        if message["reason"] != "procedure":
            raise RuntimeError("Measurement did not end normally.")
        break
    if speed_confirmed and len(observations) == 2 and not replies_sent:
        # Reverse request order deliberately; the map must still use each
        # original request. The SDK persists all output IDs before writes.
        for job, machine in (("J18", "M2"), ("J17", "M1")):
            source = observations[job]
            channel.send({"type": "submit_value", "submission_id": "dispatch-" + job,
                "measurement_id": measurement, "decision": "dispatching", "operation": "dispatch",
                "value": {"machine": machine}, "reply_handle": source["reply_handle"]}, message_id="dispatch-" + job)
        replies_sent = True
