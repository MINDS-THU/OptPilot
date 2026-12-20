"""Task-specific permissions and scoring for the generated queue Evaluation."""

import json
import sys


PROCEDURE_SERVICES = {
    "open_system", "start_candidate", "measure", "end_measurement", "get_measurement",
    "score", "close_candidate", "close_system",
}


def allowed_capacity(value):
    return isinstance(value, dict) and set(value) == {"capacity"} and type(value["capacity"]) is int and value["capacity"] in (1, 2)


def context(value):
    if value["sources"] != {}:
        raise ValueError("The queue context has no declared Sources.")
    return None


def arguments_scope(value):
    return value["operation"] == "evaluate" and value["request"] is None and allowed_capacity(value["arguments"])


def permissions(value):
    principal, service, arguments = value["principal"], value["service"], value["arguments"]
    if principal["role"] == "procedure":
        return service in PROCEDURE_SERVICES
    return (principal["role"] == "candidate" and service == "submit_value" and principal["binding"] == "fixed"
            and arguments["measurement_id"] == principal["measurement_id"] and arguments["operation"] == "evaluate"
            and arguments["decision"] == "service_capacity" and allowed_capacity(arguments["value"]))


def score(value, metric):
    sample, = value["samples"]
    history = sample["sources"]["calls"]
    if not history["available"]:
        raise ValueError("The measurement has no available call history.")
    results = [record["payload"]["result"] for record in history["value"] if record["payload"]["type"] == "call_result"]
    result, = results
    return {metric: result[metric]}


if __name__ == "__main__":
    operation = sys.argv[1]
    value = json.load(sys.stdin)
    if operation in ("completed", "waiting"):
        result = score(value, operation)
    else:
        result = {"context": context, "arguments_scope": arguments_scope, "permissions": permissions}[operation](value)
    print(json.dumps(result, allow_nan=False))
