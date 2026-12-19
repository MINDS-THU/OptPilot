"""Run the same reporting workflow used by the native Study."""

import json
import sys

from grading import evaluate


request = json.load(sys.stdin)
arguments = request["arguments"]
result = evaluate(arguments["workflow"], {"private": arguments["workload"]})
print(json.dumps(result, allow_nan=False))
