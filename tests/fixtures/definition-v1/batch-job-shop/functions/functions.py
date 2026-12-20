"""Executable fixture rules; scores are computed exclusively from call records."""

import json
import math
import sys


WEIGHTS = {"remaining_work_weight", "processing_time_weight", "machine_ready_weight", "job_ready_weight"}
PARTICIPANTS = {"shortest_first", "longest_first"}
SERVICES = {
    "open_system": {"environment", "initial", "events"},
    "start_candidate": {"participant", "candidate", "task"},
    "measure": {"request"},
    "end_measurement": {"measurement_id", "reason"},
    "get_measurement": {"measurement_id"},
    "score": {"measurement_ids"},
    "close_candidate": {"candidate_run_id"},
    "close_system": {"connection_id", "action"},
}


def valid_weights(value):
    return (isinstance(value, dict) and set(value) == WEIGHTS
            and all(type(number) in (int, float) and math.isfinite(number) and -1 <= number <= 1
                    for number in value.values()))


def context(value):
    if not isinstance(value, dict) or set(value) != {"sources", "context"} or value["sources"] != {}:
        raise ValueError("Task context expects its declared empty Sources and FunctionContext.")
    return None


def arguments_scope(value):
    return (isinstance(value, dict) and set(value) == {"operation", "arguments", "request", "parameters"}
            and value["operation"] == "evaluate" and value["request"] is None
            and valid_weights(value["arguments"]))


def permissions(value):
    if not isinstance(value, dict) or set(value) != {"principal", "service", "arguments"}:
        return False
    principal, service, arguments = value["principal"], value["service"], value["arguments"]
    if not isinstance(principal, dict) or not isinstance(arguments, dict) or not isinstance(principal.get("run_id"), str):
        return False
    if principal.get("role") == "candidate":
        return (service == "submit_value" and principal.get("participant") in PARTICIPANTS
                and principal.get("binding") == "fixed" and isinstance(principal.get("measurement_id"), str)
                and set(arguments) == {"submission_id", "measurement_id", "decision", "operation", "value"}
                and arguments["measurement_id"] == principal["measurement_id"]
                and arguments["decision"] == "dispatch" and arguments["operation"] == "evaluate"
                and valid_weights(arguments["value"]))
    if principal.get("role") != "procedure" or service not in SERVICES or set(arguments) != SERVICES[service]:
        return False
    if service == "open_system":
        return arguments["environment"] == "job_shop" and arguments["events"] == [] and isinstance(arguments["initial"], dict)
    if service == "start_candidate":
        return arguments["participant"] in PARTICIPANTS and all(isinstance(arguments[key], str) for key in ("candidate", "task"))
    if service == "measure":
        request = arguments["request"]
        return (isinstance(request, dict) and set(request) == {"submission_id", "participant", "purpose", "candidate_run_id", "instance", "connection_id"}
                and request["participant"] in PARTICIPANTS and request["purpose"] == "final"
                and all(isinstance(item, str) for item in request.values()))
    if service == "end_measurement":
        return isinstance(arguments["measurement_id"], str) and arguments["reason"] == "procedure"
    if service == "score":
        return isinstance(arguments["measurement_ids"], list) and len(arguments["measurement_ids"]) == 1 and isinstance(arguments["measurement_ids"][0], str)
    if service == "close_system":
        return isinstance(arguments["connection_id"], str) and arguments["action"] == "terminate"
    return all(isinstance(item, str) for item in arguments.values())


def score(value):
    if not isinstance(value, dict) or set(value) != {"samples"} or not isinstance(value["samples"], list) or not value["samples"]:
        raise ValueError("Score requires actual frozen measurement samples.")
    makespans = []
    for sample in value["samples"]:
        source = sample["sources"]["calls"]
        if source.get("available") is not True or not isinstance(source.get("value"), list):
            raise ValueError("Actual call records are unavailable.")
        results = {}
        for record in source["value"]:
            payload = record["payload"]
            if payload["type"] != "call_result":
                continue
            result = payload["result"]
            amount = result["makespan"]
            if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
                raise ValueError("A call result has no finite nonnegative makespan.")
            call_id = payload["call_id"]
            if call_id in results and results[call_id] != result:
                raise ValueError("Conflicting raw results for one physical call.")
            results[call_id] = result
        if len(results) != 1:
            raise ValueError("Each fixed on_start measurement needs exactly one actual call result.")
        makespans.append(next(iter(results.values()))["makespan"])
    return {"makespan": sum(makespans) / len(makespans), "sample_count": len(makespans)}


if __name__ == "__main__":
    functions = {"context": context, "arguments_scope": arguments_scope, "permissions": permissions, "score": score}
    result = functions[sys.argv[1]](json.load(sys.stdin))
    json.dump(result, sys.stdout, allow_nan=False, separators=(",", ":"))
    sys.stdout.write("\n")
