"""Confirm actual Candidate receipt of its own rewards before returning."""

import json
import os
import sys


def run(channel):
    options = channel.receive()["payload"]["options"]
    receives_reward, fail_final = options["receives_reward"], options["fail_final"]
    measurement = None
    rewards = []
    while True:
        envelope = channel.receive()
        if envelope is None:
            raise RuntimeError("Candidate channel ended before measurement_ended.")
        message = envelope["payload"]
        kind = message["type"]
        if kind == "measurement_started":
            measurement = message["measurement_id"]
        elif kind == "reward":
            if not receives_reward or measurement is None or message["measurement_id"] != measurement or message["decision"] != "dispatching":
                raise RuntimeError("Unexpected reward recipient or measurement.")
            rewards.append([message["final"], message["data"]])
        elif kind == "observation":
            if not receives_reward or message["measurement_id"] != measurement or message["data"] != {"job": "J17", "temperature": 21}:
                raise RuntimeError("Unexpected job observation.")
            channel.send({"type": "submit_value", "submission_id": "dispatch-J17", "measurement_id": measurement,
                          "decision": "dispatching", "operation": "dispatch", "value": {"machine": "M1"},
                          "reply_handle": message["reply_handle"]}, message_id="dispatch-J17")
        elif kind == "interface_error":
            raise RuntimeError("Core rejected a Candidate message: " + message["code"])
        elif kind == "measurement_ended":
            expected = [[False, {"temperatures": []}], [False, {"temperatures": [21]}]] if receives_reward else []
            if receives_reward and not fail_final:
                expected.append([True, {"temperatures": [21]}])
            valid_reasons = {"task_stop", "failed"} if fail_final else {"task_stop"}
            if measurement is None or message["measurement_id"] != measurement or rewards != expected or message["reason"] not in valid_reasons:
                raise RuntimeError("Measurement ended before its expected reward receipts: " + json.dumps(rewards))
            return {"receives_reward": receives_reward, "rewards": rewards, "reason": message["reason"]}


if __name__ == "__main__":
    sys.path.insert(0, os.environ["OPTPILOT_CANDIDATE_SDK"])
    from candidate import Channel

    receipt = run(Channel("/work/messages.sqlite3"))
    print("reward-stop received " + json.dumps(receipt), file=sys.stderr, flush=True)
