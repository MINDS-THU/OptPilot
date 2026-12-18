"""A deterministic SimCraft model for the Core CallbackAdapter journal."""

from uuid import uuid4

from jsonschema.exceptions import ValidationError

from .simcraft import _Contract, _copy, _digest, _finite_seconds


def build_external(model, contract, initial):
    from simcraft_worlds.workbench import Coordinator, DecisionGateway

    runtime = model.build(_copy(initial), external=True)
    return _check_external(runtime, contract, Coordinator, DecisionGateway)


def _check_external(runtime, contract, Coordinator, DecisionGateway):
    try:
        if not isinstance(runtime, Coordinator):
            raise ValueError("Expected a SimCraft Coordinator")
        gateways = [s.component_id for s in runtime.sessions.values() if isinstance(s, DecisionGateway) and s.external]
        if gateways != ([contract.binding["gateway"]] if contract.operations else []):
            raise ValueError("Expected the declared external gateway")
        for source in contract.binding.get("event_sources", {}).values():
            name, port = source.split(".")
            session = runtime.sessions.get(name)
            if session is None or session.describe().outputs.get(port) != "event":
                raise ValueError(f"Unknown SimCraft event output {source}")
        return runtime
    except BaseException:
        runtime.close()
        raise


class SimCraftCallback:
    """Keep one live world as a cache. The committed JSON state is authoritative.

    Each transition saves its input, not the SDK's ephemeral request IDs. A host
    restart, switching systems, or a rolled-back SQL transaction invalidates the
    cache. Rebuild the original sequence and check every public output before
    accepting another action. Replayed callbacks never go back to the outbox.
    """

    def __init__(self, model):
        self.capture_source = self.capture_directory = self.capture = None
        self.model = model
        self.synchronous_decision = None
        self.contract = _Contract(model)
        self.sources = {v: k for k, v in self.contract.binding.get("event_sources", {}).items()}
        self.runtime = None
        self.cached = None
        self.publications = []

    def close(self):
        runtime, self.runtime, self.cached = self.runtime, None, None
        self.publications.clear()
        self.capture = None
        if runtime is not None:
            runtime.close()

    def _publication(self, entry):
        if entry["type"] != "publication" or entry["source"] not in self.sources:
            return
        event, data = self.sources[entry["source"]], _copy(entry["value"])
        self.contract.events[event].validate(data)
        self.publications.append((entry["stamp"]["time"], {"event": event, "data": data}))

    def _start(self, initial, instance):
        self.close()
        if self.capture_source is not None and self.capture_directory is not None:
            from simcraft_worlds.workbench import Coordinator, DecisionGateway
            from ._measurement_replays import Capture
            self.capture = Capture(self.capture_source, self.capture_directory, initial, instance)
            self.runtime = _check_external(self.capture.runtime, self.contract, Coordinator, DecisionGateway)
        else:
            self.runtime = build_external(self.model, self.contract, initial)
        if self.sources:
            self.runtime.add_semantic_listener(self._publication)
        return {"instance": instance, "initial": _copy(initial), "clock": 0.0, "pending": None, "steps": [],
                "digest": _digest(initial), "events_digest": None, "done": False}

    def _advance(self, state, step, *, restoring=False):
        # A prepared response can produce effects at the same simulation time.
        # Settle it before forecasting the next invocation.
        target = step.get("target", state["clock"])
        # Only exact advances after the first ordinary request/response may
        # co-simulate. The initial call always goes through Task admission.
        # Restore only recorded decisions. Never invoke a live controller for
        # old steps, even if the original host used the request-by-request path.
        replay = restoring and "responses" in step
        direct = ((replay if restoring else self.synchronous_decision is not None)
                  and "target" in step and bool(state["steps"]) and "reply" in state["steps"][-1])
        answers = step.get("responses", [])
        index = 0
        prefix = None
        previous = state["clock"]
        while True:
            boundary = self.runtime.advance(target)
            pending = self.contract.boundary(boundary, previous, target)
            if pending and direct and index < 2048:
                previous = boundary.time
                identity = f"co-sim-{state['instance']}-{len(state['steps'])}-{index}"
                request = {"request_id": identity, "at": boundary.time, **pending}
                if replay:
                    if index >= len(answers):
                        raise RuntimeError("SimCraft synchronous history is incomplete")
                    value = answers[index]
                else:
                    value = _copy(self.synchronous_decision(_copy(request)))
                    answers.append(value)
                reply = self.contract.reply(pending["operation"], value)
                if self.capture is not None:
                    self.capture.decide(boundary.time, pending, value)
                self.runtime.respond(boundary.request.request_id, _copy(reply))
                prefix = _digest([prefix, request, reply])
                index += 1
                continue
            if pending or self.publications or "target" in step or target == self.contract.horizon:
                break
            forecast = self.runtime.invocation_forecast(limit=1)
            at = forecast[0].at if forecast else None
            if at is not None and (not _finite_seconds(at) or at <= target):
                raise RuntimeError("SimCraft forecast did not advance the clock")
            target = self.contract.horizon if at is None else min(at, self.contract.horizon)

        if replay and (index != len(answers) or prefix != step.get("decision_digest")):
            raise RuntimeError("SimCraft synchronous history diverged")
        if index and not restoring:
            step.update(responses=answers, decision_digest=prefix)
        outputs = []
        for clock, event in self.publications:
            if not _finite_seconds(clock) or not state["clock"] <= clock <= boundary.time:
                raise ValueError("Publication is outside its SimCraft clock prefix")
            state["clock"] = clock
            state["events_digest"] = _digest([state["events_digest"], event])
            outputs.append((clock, {"type": "event", **event}))
        self.publications.clear()
        state["clock"] = boundary.time
        if pending is not None:
            state["pending"] = {"request_id": f"decision-{state['instance']}-{len(state['steps'])}", **pending}
            outputs.append((boundary.time, {"type": "operation_requested", **state["pending"]}))
        elif boundary.time == self.contract.horizon:
            completed = self.contract.finish(self.model.finish(self.runtime))
            digest = None
            for row in completed["events"]:
                event = row if self.contract.routed else {"event": next(iter(self.contract.events)), "data": row}
                digest = _digest([digest, event])
                if not self.sources:
                    # Legacy models only promise a final report. Never infer a
                    # publication clock or subscribe to an undeclared port.
                    outputs.append((boundary.time, {"type": "event", **event}))
            if self.sources and digest != state["events_digest"]:
                raise ValueError("Published events differ from the SimCraft completion report")
            state["done"] = True
        return outputs

    def _step(self, state, step, *, restoring=False):
        if "reply" in step:
            pending = state["pending"]
            reply = self.contract.reply(pending["operation"], step["reply"])
            if self.capture is not None:
                self.capture.decide(state["clock"], pending, step["reply"])
            self.runtime.respond(self.runtime.pending_decision.request_id, reply)
            state["pending"] = None
            outputs = []
        else:
            outputs = self._advance(state, step, restoring=restoring)
        if self.capture is not None:
            self.capture.record(state, outputs)
        state["steps"].append(step)
        state["digest"] = _digest([state["digest"], step, state["clock"], outputs])
        return outputs

    def _commit(self, state, step, emit):
        try:
            if self.cached != _digest(state):
                restored = self._start(state["initial"], state["instance"])
                for original in state["steps"]:
                    self._step(restored, original, restoring=True)
                if _digest(restored) != _digest(state):
                    raise RuntimeError("SimCraft replay diverged from the committed callback history")
            outputs = self._step(state, step)
            end = state["clock"]
            for clock, message in outputs:
                state["clock"] = clock
                emit(_copy(message))
            state["clock"] = end
            if state["done"]:
                self.close()
            else:
                self.cached = _digest(state)
        except BaseException:
            self.close()
            raise

    def initialize(self, initial, emit):
        self.contract.initial.validate(initial)
        state = self._start(initial, uuid4().hex)
        self.cached = _digest(state)
        self._commit(state, {"target": 0.0}, emit)
        return state

    def system_time(self, state):
        return state["clock"]

    def submit(self, state, call, request, emit):
        pending = state["pending"]
        if (not pending or call.get("request_id") != pending["request_id"]
                or call["operation"] != pending["operation"] or request != {"data": pending["data"]}):
            raise ValueError("Reply to the original open SimCraft decision")
        try:
            self._commit(state, {"reply": _copy(call["arguments"])}, emit)
        except ValidationError as exc:
            raise ValueError("Rejected SimCraft decision") from exc
        return {"call_id": call["call_id"], "status": "succeeded", "uncertainty": False,
                "uncertain_about": [], "result_status": "available", "result": _copy(call["arguments"])}

    def advance(self, state, until, emit):
        if state["pending"] or state["done"]:
            return []
        if until == {"next_event": True}:
            self._commit(state, {"next_event": True}, emit)
            return []
        if set(until) == {"seconds"} and _finite_seconds(until["seconds"]) and until["seconds"] >= 0:
            return self.advance_exact(state, min(state["clock"] + until["seconds"], self.contract.horizon), emit)
        raise ValueError("Expected seconds or next_event")

    def advance_exact(self, state, target, emit):
        if state["pending"] or state["done"]:
            raise ValueError("Cannot advance a pending or completed SimCraft world")
        if not _finite_seconds(target) or not state["clock"] <= target <= self.contract.horizon:
            raise ValueError("Exact advance outside the SimCraft clock horizon")
        self._commit(state, {"target": target}, emit)
        return []

    def cancel(self, state, call_id, emit):
        raise ValueError("SimCraft decisions are acknowledged immediately")
