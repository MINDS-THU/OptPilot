"""End one measurement after both actor-owned calls have completed."""

from driver import read, service


def main():
    start = read()
    options, evaluation = start["options"], start["evaluation"]
    session = service("open_system", {"environment": "factory", "initial": options["initial"], "events": []})
    connection = session["connection_id"]
    candidate = service("start_candidate", {"participant": "controller",
                        "candidate": evaluation["participants"]["controller"], "task": options["task"]})
    measurement = service("measure", {"request": {"submission_id": "background-scenario", "participant": "controller",
                         "purpose": "final", "candidate_run_id": candidate, "instance": options["instance"],
                         "connection_id": connection}})
    while True:
        current = service("get_measurement", {"measurement_id": measurement})
        if current["status"] == "completed":
            break
        if current["status"] not in ("preparing", "running", "closing"):
            raise RuntimeError("Background scenario could not complete: " + current["status"])
    service("close_candidate", {"candidate_run_id": candidate})
    closed = service("close_system", {"connection_id": connection, "action": "terminate"})
    if not closed["terminated"]:
        raise RuntimeError("System termination is unconfirmed.")


if __name__ == "__main__":
    main()
