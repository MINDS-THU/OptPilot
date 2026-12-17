"""Let Task.stop end the measurement, then exercise the live connection."""

import json
import sys


completed = {}
counter = 0


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Core channel ended before completion.")
    return json.loads(line)


def service(method, params):
    global counter
    counter += 1
    identity = "interaction-service-" + str(counter)
    request = {"id": identity, "method": method, "params": params}
    sys.stdout.write(json.dumps(request) + "\n")
    sys.stdout.flush()
    while True:
        reply = read()
        if reply["id"] != identity:
            if reply["id"] not in completed or (reply["outcome"] != "unconfirmed" and reply != completed[reply["id"]]):
                raise RuntimeError("Unknown or changed service response.")
            continue
        if reply["outcome"] == "unconfirmed":
            continue
        if reply["outcome"] != "ok":
            raise RuntimeError(method + " failed: " + reply["outcome"])
        completed[identity] = reply
        return reply["value"]


def main():
    start = read()
    options, evaluation = start["options"], start["evaluation"]
    session = service("open_system", {"environment": "factory", "initial": options["initial"],
                                     "events": ["temperature", "job_completed"]})
    connection = session["connection_id"]
    candidate = service("start_candidate", {"participant": "controller", "candidate": evaluation["participants"]["controller"],
                                            "task": options["task"]})
    measurement = service("measure", {"request": {"submission_id": "interactive-measurement", "participant": "controller",
        "purpose": "final", "candidate_run_id": candidate, "instance": options["instance"], "connection_id": connection}})
    while True:
        current = service("get_measurement", {"measurement_id": measurement})
        if current["status"] == "running":
            break
        if current["status"] != "preparing":
            raise RuntimeError("Measurement startup failed.")
    service("advance_system", {"connection_id": connection, "until": {"next_event": True}})
    expected_requests = {"dispatch:" + job["id"] for job in options["initial"]["jobs"]}
    while True:
        requests = service("list_requests", {"connection_id": connection})
        answered = {item["request_id"] for item in requests if item["state"] == "closed" and item["reason"] == "answered"}
        if answered == expected_requests:
            break
    service("advance_system", {"connection_id": connection, "until": {"seconds": options["horizon"]}})
    expected = "failed" if options["fail_final"] else "completed"
    while True:
        current = service("get_measurement", {"measurement_id": measurement})
        if current["status"] == expected:
            break
        if current["status"] not in ("running", "closing"):
            raise RuntimeError("Task.stop did not produce the expected measurement outcome.")
    service("advance_system", {"connection_id": connection, "until": {"seconds": 1}})
    if not options["fail_final"]:
        scored = service("score", {"measurement_ids": [measurement]})
        if scored["status"] != "complete":
            raise RuntimeError("Score calculation failed.")
    closed = service("close_system", {"connection_id": connection, "action": "terminate"})
    if not closed["terminated"]:
        raise RuntimeError("System termination is unconfirmed.")


if __name__ == "__main__":
    main()
