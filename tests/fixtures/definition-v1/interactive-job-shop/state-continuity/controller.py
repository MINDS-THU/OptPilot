"""Submit a speed derived from the number of measurements seen by this process."""

import os
import sys


def run(channel):
    start = channel.receive()["payload"]
    if start["type"] != "program_started":
        raise RuntimeError("Expected the fixed startup envelope.")
    count = 0
    while (envelope := channel.receive()) is not None:
        message = envelope["payload"]
        if message["type"] == "measurement_started":
            count += 1
            identity = f"speed-{count}"
            channel.send({"type": "submit_value", "submission_id": identity,
                          "measurement_id": message["measurement_id"], "decision": "speed",
                          "operation": "set_speed", "value": {"machine": "M1", "speed": count}},
                         message_id=identity)
        elif message["type"] == "interface_error":
            raise RuntimeError("Core rejected a Candidate message: " + message["code"])


if __name__ == "__main__":
    sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
    from candidate import Channel

    run(Channel("/work/messages.sqlite3"))
