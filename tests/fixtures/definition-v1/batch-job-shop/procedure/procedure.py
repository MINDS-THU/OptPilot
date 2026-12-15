"""Sequential real service procedure for the bounded two-Candidate fixture."""

import json
import sys


COMPLETED = {}


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Core procedure channel closed before confirmation.")
    return json.loads(line)


def service(identity, method, params):
    request = {"id": identity, "method": method, "params": params}

    def send():
        sys.stdout.write(json.dumps(request, allow_nan=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    send()
    retried = False
    while True:
        while True:
            reply = read()
            if reply.get("id") == identity:
                break
            old = COMPLETED.get(reply.get("id"))
            if old is None:
                raise RuntimeError("Core returned a reply for an unknown service identity.")
            if reply.get("outcome") != "unconfirmed" and reply != old:
                raise RuntimeError("A completed service identity received conflicting terminal content.")
            # At-least-once transport can deliver an old terminal acknowledgement
            # or old unconfirmed observation after the next request was issued.
        if reply["outcome"] == "unconfirmed":
            if not retried:
                send()  # Exercise one exact retry, then await pushed updates.
                retried = True
            continue  # The gateway pumps pending requests under this same ID.
        if reply["outcome"] != "ok":
            raise RuntimeError("Service rejected or failed: " + method)
        COMPLETED[identity] = reply
        return reply["value"]


def main():
    start = read()
    if start.get("type") != "program_started" or start.get("role") != "procedure":
        raise ValueError("Expected the article's procedure ProgramStart.")
    options, evaluation = start["options"], start["evaluation"]
    prefix = start["program_run_id"] + ":job-shop:"
    opened = service(prefix + "open", "open_system", {"environment": "job_shop", "initial": options["initial"], "events": []})
    connection_id = opened["connection_id"]
    for participant in ("shortest_first", "longest_first"):
        cause = prefix + participant + ":"
        candidate = service(cause + "candidate", "start_candidate", {
            "participant": participant, "candidate": evaluation["participants"][participant], "task": options["task"]})
        measurement = service(cause + "measure", "measure", {"request": {
            "submission_id": cause + "measurement", "participant": participant, "purpose": "final",
            "candidate_run_id": candidate, "instance": options["instance"], "connection_id": connection_id}})
        service(cause + "end", "end_measurement", {"measurement_id": measurement, "reason": "procedure"})
        query = 0
        while True:
            # A new read ID may observe new confirmed state; retries of each
            # request still use its same ID inside service(). No sleep decides
            # completion and no raw-call fields are assumed here.
            state = service(cause + "measurement-state:" + str(query), "get_measurement", {"measurement_id": measurement})
            if state["status"] in ("completed", "failed", "cancelled", "unsupported"):
                if state["status"] != "completed":
                    raise RuntimeError("Actual measurement did not complete: " + state["status"])
                break
            query += 1
        result = service(cause + "score", "score", {"measurement_ids": [measurement]})
        if result["status"] != "complete":
            raise RuntimeError("Actual score is not complete.")
        service(cause + "close", "close_candidate", {"candidate_run_id": candidate})
    closed = service(prefix + "terminate", "close_system", {"connection_id": connection_id, "action": "terminate"})
    if not closed["disconnected"] or not closed["terminated"]:
        raise RuntimeError("Actual system cleanup is not confirmed.")


if __name__ == "__main__":
    main()
