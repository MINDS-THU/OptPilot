"""Resolve and authorize the background speed independently of Candidate."""

import json
import sys


def context(value):
    cut = value["context"]
    if cut["measurement_start"] is not None or cut["measurement_end"] is not None:
        raise ValueError("The background context must precede the measurement start.")
    return {"machine": "M2"}


def map_speed(value):
    if value["request"] is not None:
        raise ValueError("This speed controller does not receive raw requests.")
    return {"machine": "M2", "speed": value["value"]["speed"]}


def scope(value):
    return value["operation"] == "set_speed" and value["arguments"] == {"machine": "M2", "speed": 1.5}


def permissions(value):
    principal = value["principal"]
    if principal["role"] == "procedure":
        return value["service"] in {"open_system", "start_candidate", "measure", "get_measurement", "close_candidate", "close_system"}
    if value["service"] != "submit_value":
        return False
    arguments = value["arguments"]
    if principal.get("participant") != "controller" or arguments["measurement_id"] != principal.get("measurement_id"):
        return False
    if principal["role"] == "background":
        return "binding" not in principal and "prepare_index" not in principal and arguments["decision"] == "background"
    return principal["role"] == "candidate" and principal["binding"] == "controller" and arguments["decision"] == "speed"


def stop(value):
    results = [record["payload"]["result"] for record in value["sources"]["speed"]["value"]
               if record["payload"]["type"] == "call_result"]
    return {result["machine"]: result["speed"] for result in results} == {"M1": 1, "M2": 1.5}


if __name__ == "__main__":
    function = {"context": context, "map": map_speed, "permissions": permissions, "scope": scope, "stop": stop}
    json.dump(function[sys.argv[1]](json.load(sys.stdin)), sys.stdout, allow_nan=False)
    sys.stdout.write("\n")
