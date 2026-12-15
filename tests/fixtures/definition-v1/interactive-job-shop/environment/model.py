"""Small deterministic callback job shop; all persistent state is explicit JSON.

Each job requests a machine. Dispatch starts a long call; set_speed affects
remaining work from the current simulation clock. advance can continue one
machine while another job awaits its callback. No result is precomputed.
"""

from copy import deepcopy


def snapshot(call_id, status, result=None):
    value = {"call_id": call_id, "status": status, "uncertainty": False, "uncertain_about": [],
             "result_status": "available" if status == "succeeded" else "unavailable" if status == "cancelled" else "pending"}
    if status == "succeeded":
        value["result"] = result
    return value


class JobShopModel:
    def initialize(self, initial, emit):
        jobs = deepcopy(initial["jobs"])
        if len({job["id"] for job in jobs}) != len(jobs):
            raise ValueError("Job identifiers must be distinct.")
        return {"now": 0, "arrivals_pending": True, "jobs": {job["id"]: job for job in jobs},
                "machines": {name: {"speed": 1, "call": None} for name in initial["machines"]},
                "calls": {}, "completed": [], "temperature": initial["temperature"]}

    def system_time(self, state):
        return state["now"]

    def submit(self, state, call, request, emit):
        arguments = call["arguments"]
        machine = state["machines"].get(arguments["machine"])
        if machine is None:
            raise ValueError("Unknown machine.")
        if call["operation"] == "set_speed":
            machine["speed"] = arguments["speed"]
            return snapshot(call["call_id"], "succeeded", {"machine": arguments["machine"], "speed": machine["speed"]})
        job_id = arguments["job"]
        if request is None or job_id != request["data"]["job"]:
            raise ValueError("Dispatch must target the original requested job.")
        job = state["jobs"].get(job_id)
        if job is None or machine["call"] is not None or any(item["job"] == job_id for item in state["calls"].values()):
            raise ValueError("Job or machine is no longer available.")
        duration = job["work"].get(arguments["machine"])
        if duration is None:
            raise ValueError("This job cannot run on the chosen machine.")
        state["calls"][call["call_id"]] = {"job": job_id, "machine": arguments["machine"], "remaining": duration,
                                                "start": state["now"], "status": "running"}
        machine["call"] = call["call_id"]
        return snapshot(call["call_id"], "running")

    def advance(self, state, until, emit):
        if state["arrivals_pending"]:
            for index, job in enumerate(state["jobs"].values()):
                state["temperature"] += index
                emit({"type": "event", "event": "temperature", "data": {"value": state["temperature"]}})
                emit({"type": "operation_requested", "operation": "dispatch", "request_id": "dispatch:" + job["id"],
                      "data": {"job": job["id"], "private": job["private"]}})
            state["arrivals_pending"] = False
            return []
        running = {identity: call for identity, call in state["calls"].items() if call["status"] == "running"}
        if not running:
            return []
        due = min(call["remaining"] / state["machines"][call["machine"]]["speed"] for call in running.values())
        target = state["now"] + (until["seconds"] if "seconds" in until else due)
        completed = []
        while running:
            due = min(call["remaining"] / state["machines"][call["machine"]]["speed"] for call in running.values())
            elapsed = min(due, target - state["now"])
            state["now"] += elapsed
            for identity, call in list(running.items()):
                call["remaining"] = max(0, call["remaining"] - elapsed * state["machines"][call["machine"]]["speed"])
                if call["remaining"] <= 1e-9:
                    call["status"], call["end"] = "succeeded", state["now"]
                    state["machines"][call["machine"]]["call"] = None
                    result = {"job": call["job"], "machine": call["machine"], "start": call["start"], "end": call["end"],
                              "duration": call["end"] - call["start"]}
                    state["completed"].append(result)
                    completed.append(snapshot(identity, "succeeded", result))
                    emit({"type": "event", "event": "job_completed", "call_id": identity, "data": result})
                    del running[identity]
            if state["now"] >= target or not running:
                break
        state["now"] = target
        return completed

    def cancel(self, state, call_id, emit):
        call = state["calls"][call_id]
        call["status"] = "cancelled"
        state["machines"][call["machine"]]["call"] = None
        return snapshot(call_id, "cancelled")
