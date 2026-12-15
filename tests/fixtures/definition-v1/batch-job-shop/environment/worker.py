"""Thin JSON wrapper around the unchanged independent job-shop simulator."""

import json
import sys

from simulator import load_instance, schedule_by_dispatch_rule, summarize_schedule, weighted_dispatch_score


def main():
    value = json.load(sys.stdin)
    if not isinstance(value, dict) or set(value) != {"initial", "arguments"}:
        raise ValueError("Expected fixed initial problem and dispatch weights.")
    instance = load_instance(value["initial"])
    schedule = schedule_by_dispatch_rule(instance, weighted_dispatch_score(value["arguments"]))
    json.dump(summarize_schedule(instance, schedule), sys.stdout, allow_nan=False, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
