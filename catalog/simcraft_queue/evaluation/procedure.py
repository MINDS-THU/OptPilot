"""Run both fixed Candidates through the ordinary OptPilot procedure channel."""

import json
import sys


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Core closed the procedure channel before confirmation.")
    return json.loads(line)


def main():
    start = read()
    if start.get("type") != "program_started" or start.get("role") != "procedure":
        raise RuntimeError("A Procedure ProgramStart is required.")
    options = start["options"]
    prefix = start["program_run_id"] + ":queue:"
    terminal = {}

    def service(name, method, params):
        identity = prefix + name
        request = json.dumps({"id": identity, "method": method, "params": params}, allow_nan=False)
        print(request, flush=True)
        retried = False
        while True:
            reply = read()
            if reply["id"] != identity:
                if reply["id"] not in terminal or (reply["outcome"] != "unconfirmed" and terminal[reply["id"]] != reply):
                    raise RuntimeError("Core returned a conflicting service reply.")
                continue
            if reply["outcome"] == "unconfirmed":
                if not retried:
                    print(request, flush=True)
                    retried = True
                continue
            if reply["outcome"] != "ok":
                raise RuntimeError(f"{method} returned {reply['outcome']}.")
            terminal[identity] = reply
            return reply["value"]

    connection = service("open", "open_system", {"environment": "queue", "initial": options["initial"], "events": []})
    for participant, candidate_ref in start["evaluation"]["participants"].items():
        candidate = service(participant + ":start", "start_candidate", {"participant": participant, "candidate": candidate_ref,
                                                                        "task": options["task"]})
        measurement = service(participant + ":measure", "measure", {"request": {
            "submission_id": prefix + participant, "participant": participant, "purpose": "final",
            "candidate_run_id": candidate, "instance": options["instance"], "connection_id": connection["connection_id"],
        }})
        service(participant + ":end", "end_measurement", {"measurement_id": measurement, "reason": "procedure"})
        for index in range(500):
            state = service(f"{participant}:state:{index}", "get_measurement", {"measurement_id": measurement})["status"]
            if state == "completed":
                break
            if state in ("failed", "cancelled", "unsupported"):
                raise RuntimeError(f"Measurement ended as {state}.")
        else:
            raise RuntimeError("Measurement did not reach a terminal state.")
        result = service(participant + ":score", "score", {"measurement_ids": [measurement]})
        if result["status"] != "complete":
            raise RuntimeError("Measurement has no complete ScoreResult.")
        service(participant + ":close", "close_candidate", {"candidate_run_id": candidate})
    closed = service("close", "close_system", {"connection_id": connection["connection_id"], "action": "terminate"})
    if not (closed["disconnected"] and closed["terminated"]):
        raise RuntimeError("Core did not confirm termination of the batch system.")


if __name__ == "__main__":
    main()
