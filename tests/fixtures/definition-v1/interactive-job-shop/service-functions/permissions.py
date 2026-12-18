"""Actual Evaluation permissions for the Candidate service integration fixture."""

import json
import sys


def permissions(value):
    principal, service, arguments = value["principal"], value["service"], value["arguments"]
    if principal["role"] == "candidate":
        if principal.get("participant") != "controller" or principal.get("binding") != "controller":
            return False
        if service == "submit_value":
            return arguments["measurement_id"] == principal.get("measurement_id")
        if service in ("query_call", "cancel_call"):
            return isinstance(principal.get("measurement_id"), str)
        return service == "resume" and "measurement_id" not in principal
    return principal["role"] == "procedure" and service in {
        "open_system", "start_candidate", "measure", "get_measurement", "advance_system", "list_requests",
        "read_record", "end_measurement", "score", "close_candidate", "close_system"}


if __name__ == "__main__":
    json.dump(permissions(json.load(sys.stdin)), sys.stdout, allow_nan=False)
    sys.stdout.write("\n")
