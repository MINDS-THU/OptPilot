"""Run two measurements with one Candidate and a third with a fresh process."""

from driver import read, service


def main():
    start = read()
    options, evaluation = start["options"], start["evaluation"]
    session = service("open_system", {"environment": "factory", "initial": options["initial"], "events": []})
    connection = session["connection_id"]
    measurements = []
    for group in (("first", "reused"), ("fresh",)):
        candidate = service("start_candidate", {"participant": "controller",
                            "candidate": evaluation["participants"]["controller"], "task": options["task"]})
        for label in group:
            measurement = service("measure", {"request": {"submission_id": label, "participant": "controller",
                "purpose": "final", "candidate_run_id": candidate, "instance": options["instance"],
                "connection_id": connection}})
            while True:
                current = service("get_measurement", {"measurement_id": measurement})
                if current["status"] == "completed":
                    break
                if current["status"] not in ("preparing", "running", "closing"):
                    raise RuntimeError("Measurement failed: " + current["status"])
            measurements.append(measurement)
        service("close_candidate", {"candidate_run_id": candidate})
    result = service("score", {"measurement_ids": measurements})
    if result["status"] != "complete" or result["value"] != {"speeds": [1, 2, 1]}:
        raise RuntimeError("Actual measured speeds did not preserve the requested process state.")
    closed = service("close_system", {"connection_id": connection, "action": "terminate"})
    if not closed["terminated"]:
        raise RuntimeError("System termination is unconfirmed.")


if __name__ == "__main__":
    main()
