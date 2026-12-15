"""Expose the deterministic queue's authored SimCraft decisions to OptPilot."""

import math

from model import EVENT, INITIAL_SCHEMA, INTERFACE, OPERATION, build
from worker import installed_sdk


class InteractiveQueue:
    """Build a fresh Coordinator from bounded, committed decision inputs."""

    def __init__(self):
        installed_sdk()

    def _coordinator(self, initial):
        runtime = build(initial, external=True)
        return runtime, runtime.sessions["queue"]

    def _restore(self, runtime, state):
        for tick, capacity in enumerate(state["responses"]):
            result = runtime.advance(tick)
            if result.request is None or result.time != tick:
                raise ValueError("Saved queue actions diverge from the SimCraft decision boundaries.")
            runtime.respond(result.request.request_id, capacity)
        result = runtime.advance(state["clock"])
        if result.time != state["clock"] or self._pending(state, result) != state["pending"]:
            raise ValueError("Saved queue state diverges from the SimCraft decision boundary.")

    def _pending(self, state, result):
        if result.request is None:
            return None
        return {"request_id": f"queue-capacity-{len(state['responses']) + 1}", "data": result.request.observation}

    def _request(self, state, result, emit):
        state["pending"] = self._pending(state, result)
        if state["pending"] is not None:
            emit({"type": "operation_requested", "operation": OPERATION, **state["pending"]})

    def initialize(self, initial, emit):
        state = {"initial": initial, "responses": [], "clock": 0.0, "pending": None}
        runtime, _ = self._coordinator(initial)
        try:
            self._request(state, runtime.advance(0), emit)
        finally:
            runtime.close()
        return state

    def system_time(self, state):
        return state["clock"]

    def submit(self, state, call, request, emit):
        pending = state["pending"]
        capacity = call["arguments"]
        if (pending is None or call.get("request_id") != pending["request_id"] or call["operation"] != OPERATION
                or request != {"data": pending["data"]} or type(capacity) is not int or capacity not in (1, 2)):
            raise ValueError("Use a capacity from the original queue decision request.")
        runtime, _ = self._coordinator(state["initial"])
        try:
            self._restore(runtime, state)
            runtime.respond(runtime.pending_decision.request_id, capacity)
        finally:
            runtime.close()
        state["responses"].append(capacity)
        state["pending"] = None
        return {"call_id": call["call_id"], "status": "succeeded", "uncertainty": False, "uncertain_about": [],
                "result_status": "available", "result": capacity}

    def advance(self, state, until, emit):
        if state["pending"] is not None:
            return []
        if until == {"next_event": True}:
            if state["clock"] >= state["initial"]["ticks"]:
                return []
            target = math.floor(state["clock"]) + 1
        elif set(until) == {"seconds"}:
            target = state["clock"] + until["seconds"]
        else:
            raise ValueError("Choose seconds or the next queue event.")
        return self.advance_exact(state, target, emit)

    def advance_exact(self, state, target, emit):
        if not math.isfinite(target) or target < state["clock"]:
            raise ValueError("The queue clock cannot go backwards.")
        if state["pending"] is not None:
            raise ValueError("Answer the current capacity request before advancing the queue.")
        runtime, queue = self._coordinator(state["initial"])
        try:
            self._restore(runtime, state)
            tick = queue.tick
            result = runtime.advance(target)
            state["clock"] = result.time
            if queue.tick > tick:
                emit({"type": "event", "event": EVENT, "data": queue.inspect()})
            self._request(state, result, emit)
        finally:
            runtime.close()
        return []

    def cancel(self, state, call_id, emit):
        raise ValueError("Capacity replies complete immediately.")


if __name__ == "__main__":
    from optpilot._callback_adapter_host import main

    raise SystemExit(main(InteractiveQueue()))
