"""Functions for a managed speed adjustment and its trial feedback."""

import json
import sys


def context(value):
    return None


def scope(value):
    return value["operation"] == "set_speed" and value["arguments"] == {"machine": "M1", "speed": 1.25}


def permissions(value):
    principal, service, arguments = value["principal"], value["service"], value["arguments"]
    if principal["role"] == "procedure":
        return service in {
            "start_generator", "poll_trial_requests", "complete_trial", "get_program", "select_candidate",
            "open_system", "start_candidate", "measure", "get_measurement", "score", "close_candidate", "close_system",
        }
    if principal["role"] == "generator":
        return principal["participant"] in ("search", "control") and service in {
            "publish_candidate", "submit_trial", "get_trial", "poll_trials", "finish",
        }
    return (principal["role"] == "candidate" and principal["participant"] == "search"
            and principal["binding"] == "speed" and service == "submit_value"
            and arguments["measurement_id"] == principal["measurement_id"])


def speed_results(source):
    return [record["payload"]["result"] for record in source["value"] if record["payload"]["type"] == "call_result"]


def stop(value):
    return bool(speed_results(value["sources"]["speed"]))


def score(value):
    results = [result for sample in value["samples"] for result in speed_results(sample["sources"]["speed"])]
    if len(results) != 1 or results[0]["machine"] != "M1":
        raise ValueError("Expected exactly one confirmed speed result.")
    return results[0]["speed"]


def feedback(value):
    if value["status"] == "failed":
        raise ValueError("private feedback failure")
    if (len(value["measurements"]) != 1 or len(value["scores"]) != 1
            or not any(record["payload"]["type"] == "call_result" for record in value["records"])):
        raise ValueError("Feedback did not receive the original measurement, score and call result.")
    return {"train_speed": value["scores"][0]["value"]}


if __name__ == "__main__":
    functions = {"context": context, "scope": scope, "permissions": permissions,
                 "stop": stop, "score": score, "feedback": feedback}
    print(json.dumps(functions[sys.argv[1]](json.load(sys.stdin)), allow_nan=False))
