"""Measure each configured workflow against each case using the public Procedure channel."""

import json
import sys
import time


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Core closed the Procedure channel before confirmation.")
    return json.loads(line)


def main():
    start = read()
    if start["type"] != "program_started" or start["role"] != "procedure":
        raise ValueError("Expected the Procedure ProgramStart.")
    options = start["options"]
    participants = start["evaluation"]["participants"]
    terminal = {}

    def service(key, method, params):
        identity = f"{start['program_run_id']}:reporting:{key}"
        request = json.dumps({"id": identity, "method": method, "params": params}, allow_nan=False)
        print(request, flush=True)
        while True:
            reply = read()
            if reply["id"] != identity:
                if reply["id"] not in terminal or (reply["outcome"] != "unconfirmed" and terminal[reply["id"]] != reply):
                    raise RuntimeError("Core returned a conflicting Procedure result.")
                continue
            if reply["outcome"] == "unconfirmed":
                continue
            if reply["outcome"] != "ok":
                raise RuntimeError(f"{method} ended with {reply['outcome']}: {reply.get('error')}")
            terminal[identity] = reply
            return reply["value"]

    opened = service("open", "open_system", {"environment": "reporting", "initial": None, "events": []})
    connection = opened["connection_id"]
    try:
        for case, instance in options["cases"].items():
            for participant, candidate in participants.items():
                key = case + ":" + participant
                actor = service(key + ":start", "start_candidate",
                                {"task": options["task"], "participant": participant, "candidate": candidate})
                try:
                    measurement = service(key + ":measure", "measure", {"request": {
                        "submission_id": key, "participant": participant, "purpose": "final",
                        "candidate_run_id": actor, "instance": instance, "connection_id": connection,
                    }})
                    service(key + ":end", "end_measurement", {"measurement_id": measurement, "reason": "procedure"})
                    deadline = time.monotonic() + 90
                    for index in range(2000):
                        state = service(f"{key}:poll:{index}", "get_measurement", {"measurement_id": measurement})["status"]
                        if state == "completed":
                            break
                        if state in {"failed", "cancelled", "unsupported"}:
                            raise RuntimeError(f"{key} measurement ended as {state}.")
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"{key} did not complete.")
                        time.sleep(0.05)
                    else:
                        raise TimeoutError(f"{key} exceeded its measurement poll limit.")
                    result = service(key + ":score", "score", {"measurement_ids": [measurement]})
                    if result["status"] != "complete":
                        raise RuntimeError(f"{key} has no complete ScoreResult.")
                finally:
                    service(key + ":close", "close_candidate", {"candidate_run_id": actor})
    finally:
        closed = service("close", "close_system", {"connection_id": connection, "action": "terminate"})
        if not (closed["disconnected"] and closed["terminated"]):
            raise RuntimeError("The batch system did not confirm termination.")


if __name__ == "__main__":
    main()
