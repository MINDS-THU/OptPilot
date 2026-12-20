"""Read only the declared speed call results for Stop and Score."""

import json
import sys


def speeds(sample):
    return [record["payload"]["result"]["speed"] for record in sample["sources"]["speed"]["value"]
            if record["payload"]["type"] == "call_result"]


def score(value):
    measured = [speeds(sample) for sample in value["samples"]]
    if any(len(sample) != 1 for sample in measured):
        raise ValueError("Every measurement must contain exactly one actual speed result.")
    return {"speeds": [sample[0] for sample in measured]}


if __name__ == "__main__":
    value = json.load(sys.stdin)
    result = bool(speeds(value)) if sys.argv[1] == "stop" else score(value)
    json.dump(result, sys.stdout, allow_nan=False)
    sys.stdout.write("\n")
