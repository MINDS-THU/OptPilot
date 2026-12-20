"""Check request scope and summarize the original final queue observation."""

import json
import sys


PROCEDURE_SERVICES = {"open_system", "start_candidate", "measure", "get_measurement", "advance_system",
                      "list_requests", "score", "close_candidate", "close_system", "end_measurement"}


def source(input, name):
    supplied = input["sources"][name]
    if supplied["available"] is not True:
        raise ValueError(f"{name} source is unavailable")
    return supplied["value"]


def context(input):
    return source(input, "parameters")


def observe(input):
    return source(input, "request")


def capacity(value):
    return type(value) is int and value in (1, 2)


def scope(input):
    return input["operation"] == "choose_capacity" and input["request"] is not None and capacity(input["arguments"])


def permissions(input):
    principal, service, parameters = input["principal"], input["service"], input["arguments"]
    if principal["role"] == "procedure":
        return service in PROCEDURE_SERVICES
    return (principal["role"] == "candidate" and principal["participant"] == "controller"
            and principal["binding"] == "controller" and service == "submit_value"
            and parameters["measurement_id"] == principal["measurement_id"] and parameters["decision"] == "capacity"
            and parameters["operation"] == "choose_capacity" and capacity(parameters["value"]))


def score(input):
    sample, = input["samples"]
    parameter = source(sample, "parameters")
    event = source(sample, "latest")
    boundary = sample["context"]["measurement_end"]
    if (boundary["system_time"] != parameter["ticks"] or event["system_time"] != parameter["ticks"]
            or event["payload"]["event"] != "queue_tick"):
        raise ValueError("A score requires the observed final queue tick")
    return event["payload"]["data"]


if __name__ == "__main__":
    selected = {"context": context, "observe": observe, "scope": scope, "permissions": permissions, "score": score}
    json.dump(selected[sys.argv[1]](json.load(sys.stdin)), sys.stdout, allow_nan=False)
