"""Maintain the configured speed through the BackgroundProgram channel."""

import os
import sys


def run(channel):
    start = channel.receive()["payload"]
    if start["type"] != "program_started" or start["role"] != "background":
        raise RuntimeError("Expected BackgroundProgram startup.")
    join = channel.receive()["payload"]
    if join["type"] != "background_started" or join["context"] != {"machine": "M2"}:
        raise RuntimeError("Expected the frozen background context.")
    measurement = join["measurement_id"]
    channel.send({"type": "submit_value", "submission_id": "background-speed", "measurement_id": measurement,
                  "decision": "background", "operation": "set_speed", "value": {"speed": 1.5}},
                 message_id="background-speed")
    while (envelope := channel.receive()) is not None:
        message = envelope["payload"]
        if message["type"] == "interface_error":
            raise RuntimeError("Background submission failed: " + message["code"])
        if message["type"] == "background_ended" and message["measurement_id"] == measurement:
            return
    raise RuntimeError("Background channel closed before hand-off.")


if __name__ == "__main__":
    sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
    from candidate import Channel

    run(Channel("/work/messages.sqlite3"))
