"""Run one new measurement through the fixed Task Stop."""

import json
import sys
import time


TERMINAL = {"completed", "failed", "cancelled", "unsupported"}
POLL_SECONDS = 0.1


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Core closed the Procedure channel before confirmation.")
    return json.loads(line)


def service_channel(program_run_id):
    counter = 0
    terminal = {}

    def service(method, params):
        nonlocal counter
        counter += 1
        identity = f"{program_run_id}:rerun:{counter}"
        print(json.dumps({"id": identity, "method": method, "params": params}, allow_nan=False), flush=True)
        while True:
            reply = read()
            if reply["id"] != identity:
                previous = terminal.get(reply["id"])
                if previous is None or (reply["outcome"] != "unconfirmed" and reply != previous):
                    raise RuntimeError("Core returned an unexpected Procedure service reply.")
                continue
            if reply["outcome"] == "unconfirmed":
                continue
            terminal[identity] = reply
            if reply["outcome"] != "ok":
                raise RuntimeError(f"{method} returned {reply['outcome']}: {reply.get('error')}")
            return reply["value"]

    return service


def wait_until(deadline, description):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(description)
    time.sleep(min(POLL_SECONDS, remaining))


def state_of(service, measurement):
    return service("get_measurement", {"measurement_id": measurement, "view": "summary"})


def drive_measurement(service, connection, measurement, horizon):
    current = 0
    deadline = time.monotonic() + 180
    while True:
        state = state_of(service, measurement)
        status = state["status"]
        if status in TERMINAL:
            if (status != "completed" or current != horizon or state["start"]["system_time"] != 0
                    or state["end"]["system_time"] != horizon):
                raise RuntimeError("Measurement failed to reach the declared Task Stop.")
            break
        if status != "running" or current == horizon:
            wait_until(deadline, "Timed out waiting for the measurement or its Task Stop.")
            continue
        if any(request["state"] == "open" for request in service("list_requests", connection)):
            wait_until(deadline, "The Candidate did not answer a pending model request.")
            continue
        boundary = service("advance_system", {**connection, "until": {
            "from_system_time": current, "to_system_time": horizon}})
        advanced = boundary["system_time"]
        if not current <= advanced <= horizon:
            raise RuntimeError("Core returned a system time outside the requested interval.")
        if advanced == current:
            wait_until(deadline, "The SimCraft system did not advance.")
        else:
            current = advanced
            deadline = time.monotonic() + 180
    deadline = time.monotonic() + 60
    while True:
        service("list_requests", connection)  # Ingest the final Callback record prefix.
        result = service("score", {"measurement_ids": [measurement]})
        if result["status"] == "complete":
            return
        if result["status"] in {"failed", "unsupported"}:
            raise RuntimeError("Core could not score the new measurement.")
        wait_until(deadline, "Core could not score the new measurement.")


def close_after_failure(service, connection, candidate, measurement):
    try:
        if measurement is not None:
            state = state_of(service, measurement)
            if state["status"] not in TERMINAL | {"closing"}:
                service("end_measurement", {"measurement_id": measurement, "reason": "cancelled"})
            deadline = time.monotonic() + 90
            while state_of(service, measurement)["status"] not in TERMINAL:
                wait_until(deadline, "Failed to confirm measurement termination.")
    finally:
        try:
            if candidate is not None:
                service("close_candidate", {"candidate_run_id": candidate})
        finally:
            terminate_system(service, connection)


def terminate_system(service, connection):
    closed = service("close_system", {**connection, "action": "terminate"})
    if not (closed["disconnected"] and closed["terminated"]):
        raise RuntimeError("Core did not confirm termination of the SimCraft system.")


def main():
    start = read()
    if start.get("type") != "program_started" or start.get("role") != "procedure":
        raise RuntimeError("A Procedure ProgramStart is required.")
    options = start["options"]
    service = service_channel(start["program_run_id"])
    session = service("open_system", {"environment": options["environment"], "initial": options["initial"],
                                      "events": options["events"]})
    connection = {"connection_id": session["connection_id"]}
    candidate = measurement = None
    try:
        if session["clock_mode"] != "external" or session["boundary"]["system_time"] != 0:
            raise RuntimeError("The new SimCraft system must start at time zero with an external clock.")
        participant = options["participant"]
        candidate = service("start_candidate", {"participant": participant, "task": options["task"],
            "candidate": start["evaluation"]["participants"][participant]})
        request = {**connection, "purpose": "final", "participant": participant,
                   "submission_id": f"{start['program_run_id']}:measurement-rerun",
                   "candidate_run_id": candidate, "instance": options["instance"]}
        if "control" in options:
            request["control"] = options["control"]
        measurement = service("measure", {"request": request})
        drive_measurement(service, connection, measurement, options["system_horizon"])
    except BaseException:
        close_after_failure(service, connection, candidate, measurement)
        raise
    try:
        service("close_candidate", {"candidate_run_id": candidate})
    finally:
        terminate_system(service, connection)


if __name__ == "__main__":
    main()
