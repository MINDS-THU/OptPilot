"""Reward and Stop use only the authorized scheduled FunctionContext."""

import json
import sys


def reward(value, fail_final):
    if fail_final and value["context"]["measurement_end"] is not None:
        return "intentionally incompatible final reward"
    records = value["sources"]["temperatures"]["value"]
    return {"temperatures": [record["payload"]["data"]["value"] for record in records]}


def stop(value):
    records = value["sources"]["completed"]["value"]
    return [record["payload"]["data"]["job"] for record in records] == ["J17"]


if __name__ == "__main__":
    value = json.load(sys.stdin)
    result = reward(value, sys.argv[2] == "1") if sys.argv[1] == "reward" else stop(value)
    json.dump(result, sys.stdout, allow_nan=False)
    sys.stdout.write("\n")
