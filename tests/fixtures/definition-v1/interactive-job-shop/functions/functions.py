"""Real isolated FunctionRefs for the interactive job-shop contract."""

import json
import sys


def context(value):
    return {"machines": ["M1", "M2"]}


def observe(value):
    request = value["sources"]["request"]["value"]
    temperature = value["sources"]["temperature"]["value"]
    return {"job": request["job"], "temperature": temperature["payload"]["data"]["value"]}


def map_dispatch(value):
    return {"job": value["request"]["data"]["job"], "machine": value["value"]["machine"]}


def scope(value):
    arguments = value["arguments"]
    if arguments.get("machine") not in ("M1", "M2"):
        return False
    if value["operation"] == "dispatch":
        return value["request"] is not None and arguments["job"] == value["request"]["data"]["job"]
    return value["operation"] == "set_speed" and value["request"] is None and 0 < arguments["speed"] <= 2


def response(value):
    feedback = value["sources"]["feedback"]["value"]
    result = feedback.get("result")
    if result is None:
        return None
    if feedback["operation"] == "dispatch":
        return {"job": result["job"], "end": result["end"]}
    return {"machine": result["machine"], "speed": result["speed"]}


def permissions(value):
    principal = value["principal"]
    if principal["role"] == "candidate":
        return (principal.get("participant") == "controller" and principal.get("binding") == "controller"
                and value["service"] == "submit_value"
                and value["arguments"]["measurement_id"] == principal.get("measurement_id"))
    return principal["role"] == "procedure" and value["service"] in {
        "open_system", "start_candidate", "measure", "get_measurement", "advance_system", "list_requests",
        "read_record", "end_measurement", "score", "close_candidate", "close_system"}


def score(value):
    results = {}
    for sample in value["samples"]:
        for record in sample["sources"]["dispatches"]["value"]:
            payload = record["payload"]
            if payload["type"] == "call_result":
                results[payload["call_id"]] = payload["result"]
    if not results:
        raise ValueError("No completed dispatch results.")
    return {"makespan": max(result["end"] for result in results.values()), "completed": len(results)}


if __name__ == "__main__":
    functions = {"context": context, "observe": observe, "map_dispatch": map_dispatch,
                 "scope": scope, "response": response, "permissions": permissions, "score": score}
    json.dump(functions[sys.argv[1]](json.load(sys.stdin)), sys.stdout, allow_nan=False)
    sys.stdout.write("\n")
