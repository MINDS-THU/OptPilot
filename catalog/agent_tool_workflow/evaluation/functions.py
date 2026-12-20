"""Explicit scope, permissions and scoring for a batch Evaluation."""

import json
import sys


SERVICES = {
    "open_system", "start_candidate", "measure", "end_measurement", "get_measurement",
    "score", "close_candidate", "close_system",
}


def context(payload):
    return payload["sources"]["parameters"]["value"]


def map_workload(payload):
    return {"workload": payload["parameters"], "workflow": payload["value"]}


def scope(payload):
    return (payload["operation"] == "evaluate_workload" and payload["request"] is None
            and payload["arguments"]["workload"] == payload["parameters"])


def permissions(payload):
    principal, service, arguments = (payload[name] for name in ("principal", "service", "arguments"))
    if principal["role"] == "procedure":
        return service in SERVICES
    return (principal["role"] == "candidate" and service == "submit_value" and principal["binding"] == "workflow"
            and arguments["measurement_id"] == principal["measurement_id"]
            and arguments["operation"] == "evaluate_workload" and arguments["decision"] == "workflow_settings")


def score(payload):
    sample, = payload["samples"]
    history = sample["sources"]["calls"]
    if not history["available"]:
        raise ValueError("There is no saved workload call for this measurement.")
    result, = [row["payload"]["result"] for row in history["value"] if row["payload"]["type"] == "call_result"]
    return result["metrics"]


if __name__ == "__main__":
    handler = {"context": context, "map": map_workload, "scope": scope,
               "permissions": permissions, "score": score}[sys.argv[1]]
    print(json.dumps(handler(json.load(sys.stdin)), allow_nan=False))
