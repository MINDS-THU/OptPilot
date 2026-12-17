"""A synthetic packing cell. Run this file with SimCraft alone."""

import json

from simcraft_worlds.workbench import Coordinator, DecisionGateway, PreparedDecision, Publication, SessionContract


def record(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def operation(observation, action):
    return {"call_mode": "on_request", "request_data_schema": observation,
            "arguments_schema": action, "result_schema": action}


INITIAL = {"express": 3, "regular": 4}
INITIAL_SCHEMA = record(**{lane: {"type": "integer", "minimum": 3, "maximum": 50} for lane in INITIAL})
COUNT = {"type": "integer", "minimum": 0}
LANE = {"type": "string", "enum": list(INITIAL)}
READY = record(lane=LANE, waiting=COUNT)
CREW = {"type": "integer", "enum": [1, 2]}
PACKED = record(lane=LANE, packed=COUNT, remaining=COUNT)
INTERFACE = {
    "operations": {
        "select_lane": operation(record(express=COUNT, regular=COUNT), LANE),
        "assign_packers": operation(READY, CREW),
    },
    "events": {"lane_ready": {"schema": READY}, "packed": {"schema": PACKED}},
}
BINDING = {
    "entrypoint": "build", "unit": "s", "horizon": 120, "gateway": "packing",
    "operations": ["select_lane", "assign_packers"],
    "event_sources": {"lane_ready": "cell.ready", "packed": "cell.packed"},
}


class Cell:
    """Two one-minute waves. Staging takes 10s, then each packer packs one order."""

    def __init__(self, initial):
        self.backlog = dict(initial)
        self.lane = self.crew = None
        self.events = []
        self.time = 0.0
        self.due = None

    def describe(self):
        return SessionContract("packing_cell", inputs={"assign": "event"},
                               outputs={"ready": "event", "packed": "event"})

    def inspect(self, binding=None):
        if self.lane is None:
            return dict(self.backlog)
        return {"lane": self.lane, "waiting": self.backlog[self.lane]}

    def operation(self):
        return "select_lane" if self.lane is None else "assign_packers"

    def initialize(self, at=0.0):
        return []

    def next_boundary(self):
        return self.due

    def acceptance_time(self, requested):
        return requested

    def react(self, at, batch):
        self.time = at
        decision, = batch
        if self.lane is None:
            self.lane, self.due = decision.value, at + 10
        else:
            self.crew, self.due = decision.value, at + 50
        return []

    def advance_to(self, target):
        self.time = target
        if target != self.due:
            return []
        self.due = None
        if self.crew is None:
            event, port, data = "lane_ready", "ready", self.inspect()
        else:
            n = min(self.backlog[self.lane], self.crew)
            self.backlog[self.lane] -= n
            event, port = "packed", "packed"
            data = {"lane": self.lane, "packed": n, "remaining": sum(self.backlog.values())}
            self.lane = self.crew = None
        self.events.append({"event": event, "data": data})
        return [Publication(port, data)]

    def close(self):
        pass


def select_lane(backlog):
    return "express" if backlog["express"] >= backlog["regular"] else "regular"


def assign_packers(ready):
    return min(ready["waiting"], 2)


POLICIES = {"select_lane": select_lane, "assign_packers": assign_packers}


def build(initial=None, *, external=False):
    initial = INITIAL if initial is None else initial
    if (not isinstance(initial, dict) or initial.keys() != INITIAL.keys()
            or any(type(v) is not int or not 3 <= v <= 50 for v in initial.values())):
        raise ValueError("Expected 3 to 50 orders in each lane")

    def prepare(action, request):
        if request.context["operation"] == "select_lane":
            if action not in INITIAL:
                raise ValueError("Unknown lane")
        elif type(action) is not int or action not in (1, 2):
            raise ValueError("Assign one or two packers")
        return PreparedDecision((Publication("choice", action),))

    runtime = Coordinator()
    cell = runtime.add_session("cell", Cell(initial))
    gateway = DecisionGateway(
        "packing", inputs={"wake": "event"}, outputs={"choice": "event"}, external=external,
        trigger=lambda _, stamp, batch: stamp.time < BINDING["horizon"],
        context=lambda _: {"operation": cell.operation()}, observe=lambda _: cell.inspect(),
        policy=lambda req: POLICIES[req.context["operation"]](req.observation), prepare=prepare,
    )
    runtime.add_session("dispatch", gateway)
    for session, ports in (("cell", ["assign", "ready", "packed"]), ("dispatch", ["wake", "choice"])):
        for port in ports:
            runtime.bind(f"{session}.{port}", session, port)
    runtime.connect("dispatch.choice", "cell.assign")
    runtime.connect("cell.ready", "dispatch.wake")
    runtime.connect("cell.packed", "dispatch.wake")
    return runtime


def finish(runtime):
    cell = runtime.sessions["cell"]
    return {"events": list(cell.events), "metrics": {"remaining": sum(cell.backlog.values())}}


if __name__ == "__main__":
    world = build()
    try:
        world.advance(BINDING["horizon"])
        print(json.dumps(finish(world)))
    finally:
        world.close()
