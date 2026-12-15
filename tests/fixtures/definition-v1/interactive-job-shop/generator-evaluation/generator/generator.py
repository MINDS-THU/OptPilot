"""Two isolated generators exercise trial ownership and recovery."""

import json
import sys
import time


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Generator channel ended early.")
    return json.loads(line)


def exchange(identity, method, **params):
    request = {"id": identity, "method": method, "params": params}
    while True:
        print(json.dumps(request), flush=True)
        reply = read()
        if reply["id"] != identity:
            raise RuntimeError(f"Reply belongs to another request: {reply['id']}.")
        if reply["outcome"] != "unconfirmed":
            return reply
        time.sleep(0.25)


def accepted(identity, method, **params):
    reply = exchange(identity, method, **params)
    if reply["outcome"] != "ok":
        raise RuntimeError(f"{method} rejected: {reply}")
    return reply["value"]


def rejected(identity, method, code, **params):
    reply = exchange(identity, method, **params)
    if reply["outcome"] != "rejected" or reply["error"]["code"] != code:
        raise RuntimeError(f"{method} should reject as {code}: {reply}")


def trial(submission_id, candidate, instance):
    return {"submission_id": submission_id, "candidate": candidate, "instance": instance}


def search(task, instance):
    candidate = accepted("publish", "publish_candidate", candidate={"implementations": [{"task": task, "bindings": {
        "speed": {"kind": "value", "decision": "speed", "value": {"machine": "M1", "speed": 1.25},
                  "invoke": {"when": "on_start", "operation": "set_speed"}},
    }}]})
    slow = trial("slow", candidate, instance)
    fast = trial("fast", candidate, instance)
    original = accepted("slow-initial", "submit_trial", request=slow)
    assert original["status"] == "accepted", original
    assert accepted("slow-initial", "submit_trial", request=slow) == original
    assert accepted("fast-initial", "submit_trial", request=fast)["status"] == "accepted"
    assert accepted("slow-distinct-sdk-id", "submit_trial", request=slow)["submission_id"] == "slow"
    rejected("global-id-changed", "submit_trial", "identity_conflict", request={**slow, "instance": "changed"})
    rejected("over-quota", "submit_trial", "budget_exhausted", request=trial("over-quota", candidate, instance))

    for attempt in range(80):
        snapshots = accepted(f"search-poll-{attempt}", "poll_trials", submission_ids=["slow", "fast"])
        slow_result, fast_result = snapshots
        if fast_result["status"] == "succeeded" and slow_result["status"] == "failed":
            break
        time.sleep(1)
    assert (fast_result["status"], slow_result["status"]) == ("succeeded", "failed"), snapshots
    assert fast_result["feedback"] == {"train_speed": 1.25}
    assert len(fast_result["measurement_ids"]) == 1
    assert slow_result["error"] == "Trial feedback could not be produced."
    assert "feedback" not in slow_result and "private" not in json.dumps(snapshots)
    assert accepted("slow-initial", "submit_trial", request=slow) == original
    assert accepted("finish-search", "finish", candidates=[candidate]) is None


def control(instance, candidate):
    rejected("cross-read", "get_trial", "generator_request_rejected", submission_id="fast")
    rejected("cross-poll", "poll_trials", "generator_request_rejected", submission_ids=["fast"])
    rejected("cross-id", "submit_trial", "identity_conflict", request=trial("fast", candidate, instance))
    assert accepted("finish-control", "finish", candidates=[]) is None


def main():
    start = read()
    assert set(start) == {"type", "role", "program_run_id", "options", "instances"}
    assert start["type"] == "program_started" and start["role"] == "generator"
    options = start["options"]
    instance, = start["instances"]
    assert instance == options["training"]
    if options["mode"] == "search":
        search(options["task"], instance)
    else:
        control(instance, options["control_candidate"])


if __name__ == "__main__":
    main()
