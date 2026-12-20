"""Drive two independent Generator programs, training and final evaluation."""

import json
import sys
import time


replies = {}
counter = 0


def read():
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("Procedure channel ended early.")
    return json.loads(line)


def service(method, identity=None, **params):
    global counter
    if identity is None:
        counter += 1
        identity = f"procedure-{counter}"
    print(json.dumps({"id": identity, "method": method, "params": params}), flush=True)
    while True:
        reply = read()
        if reply["id"] != identity:
            previous = replies.get(reply["id"])
            if previous is None or (reply["outcome"] != "unconfirmed" and reply != previous):
                raise RuntimeError(f"Foreign or changed reply: {reply}")
            continue
        if reply["outcome"] == "unconfirmed":
            continue
        if reply["outcome"] != "ok":
            raise RuntimeError(f"{method} failed: {reply}")
        replies[identity] = reply
        return reply["value"]


def await_trials(search_id):
    for _ in range(80):
        pending = service("poll_trial_requests")
        by_id = {item["request"]["submission_id"]: item for item in pending}
        if by_id.keys() == {"slow", "fast"}:
            assert all(item["principal"] == {"role": "generator", "run_id": search_id, "participant": "search"}
                       and not item["cancel_requested"] for item in pending), pending
            return by_id
        time.sleep(0.5)
    raise RuntimeError("Generator did not submit both trials.")


def measure(purpose, instance, task, candidate, connection, **trial_link):
    actor = service("start_candidate", participant="search", candidate=candidate, task=task)
    identity = service("measure", request={
        "submission_id": purpose + "-measure", "participant": "search", "purpose": purpose,
        "instance": instance, "candidate_run_id": actor, "connection_id": connection, **trial_link,
    })
    for _ in range(45):
        current = service("get_measurement", measurement_id=identity)
        if current["status"] == "completed":
            break
        assert current["status"] in ("preparing", "running", "closing"), current
        time.sleep(0.5)
    assert current["status"] == "completed" and current["record_ids"], current
    score = service("score", measurement_ids=[identity])
    assert score["status"] == "complete" and score["value"] == 1.25, score
    service("close_candidate", candidate_run_id=actor)
    return identity, score


def await_exits(search_id, control_id, candidate):
    running = {search_id: [candidate], control_id: []}
    for _ in range(50):
        for identity, expected in tuple(running.items()):
            state = service("get_program", run_id=identity)
            if state["status"] == "succeeded" and not state["uncertainty"]:
                assert state["candidates"] == expected, state
                del running[identity]
            else:
                assert state["status"] not in ("failed", "cancelled", "rejected"), state
        if not running:
            return
        time.sleep(0.5)
    raise RuntimeError("Generator executions did not end.")


def main():
    options = read()["options"]
    search_id = service("start_generator", participant="search")
    pending = await_trials(search_id)
    candidate = pending["fast"]["request"]["candidate"]
    assert pending["slow"]["request"]["candidate"] == candidate
    # The control program's foreign queries begin after the trial identity exists.
    control_id = service("start_generator", participant="control")
    connection = service("open_system", environment="factory", initial=options["initial"], events=[])["connection_id"]
    training, score = measure("trial", options["training"], options["task"], candidate, connection,
                              trial_submission_id="fast")
    fast = service("complete_trial", "fast-completion", submission_id="fast",
                   completion={"status": "succeeded", "measurement_ids": [training], "scores": [score]})
    assert fast["feedback"] == {"train_speed": 1.25}, fast
    failure = {"status": "failed", "measurement_ids": [], "scores": [], "error": "No trial measurement was available."}
    slow = service("complete_trial", "slow-completion", submission_id="slow", completion=failure)
    assert slow["status"] == "failed" and "feedback" not in slow, slow
    assert service("complete_trial", "slow-completion", submission_id="slow", completion=failure) == slow
    await_exits(search_id, control_id, candidate)
    assert service("poll_trial_requests") == []
    selection = service("select_candidate", participant="search", candidate=candidate, evidence=[training])
    assert selection
    final, _ = measure("final", options["final"], options["task"], candidate, connection)
    assert final != training
    assert service("close_system", connection_id=connection, action="terminate")["terminated"]


if __name__ == "__main__":
    main()
