"""Reply with the fixed capacity cycle, retaining submission IDs across replay."""

from hashlib import sha256
import os
from pathlib import Path
import sys


def run(channel):
    capacities = None
    measurement = None
    observed = {}
    sent = set()
    ended = False

    def apply(message):
        nonlocal capacities, measurement, ended
        kind = message["type"]
        if kind == "program_started":
            if message["role"] != "candidate":
                raise ValueError("Unexpected Candidate options")
            capacities = message["options"]["capacities"]
        elif kind == "measurement_started":
            measurement = message["measurement_id"]
        elif kind == "observation" and "reply_handle" in message:
            if message["measurement_id"] != measurement or message["operation"] != "choose_capacity":
                raise ValueError("Observation does not belong to this measurement")
            if message["available"] is not True:
                raise ValueError("Capacity selection inputs are unavailable")
            observed.setdefault(message["reply_handle"], len(observed))
        elif kind == "reply_revoked":
            sent.add(message["reply_handle"])
        elif kind == "measurement_ended":
            ended = True
        elif kind == "interface_error":
            raise ValueError(message["code"])

    def submit():
        for handle, index in observed.items():
            if handle in sent:
                continue
            if capacities is None:
                raise ValueError("Candidate options were not delivered")
            identity = "queue:" + sha256(handle.encode()).hexdigest()
            channel.send({"type": "submit_value", "submission_id": identity, "measurement_id": measurement,
                "decision": "capacity", "operation": "choose_capacity",
                "value": capacities[index % len(capacities)], "reply_handle": handle}, message_id=identity)
            sent.add(handle)

    cursor = 0
    while page := channel.received(after_sequence=cursor, limit=500):
        for envelope in page:
            apply(envelope["payload"])
        cursor = page[-1]["sequence"]
    if not ended:
        submit()
    while not ended:
        envelope = channel.receive()
        if envelope is None:
            raise RuntimeError("Channel closed before the measurement ended")
        apply(envelope["payload"])
        if not ended:
            submit()


if __name__ == "__main__":
    sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
    from candidate import Channel

    run(Channel(Path("/work") / "queue-messages.sqlite3"))
