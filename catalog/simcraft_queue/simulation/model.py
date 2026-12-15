"""A finite deterministic queue driven by a SimCraft Coordinator."""

INITIAL = {"arrivals": 6, "ticks": 4}
OPERATION = "choose_capacity"
EVENT = "queue_tick"
CAPACITY_SCHEMA = {"type": "integer", "enum": [1, 2]}
OBSERVATION_SCHEMA = {
    "type": "object",
    "properties": {field: {"type": "integer", "minimum": 0} for field in ("completed", "backlog", "waiting")},
    "required": ["completed", "backlog", "waiting"],
    "additionalProperties": False,
}
INTERFACE = {
    "operations": {
        OPERATION: {"call_mode": "on_request", "request_data_schema": OBSERVATION_SCHEMA,
                    "arguments_schema": CAPACITY_SCHEMA, "result_schema": CAPACITY_SCHEMA},
    },
    "events": {EVENT: {"schema": OBSERVATION_SCHEMA}},
}
INITIAL_SCHEMA = {
    "type": "object",
    "properties": {field: {"type": "integer", "minimum": 1, "maximum": 100} for field in ("arrivals", "ticks")},
    "required": ["arrivals", "ticks"],
    "additionalProperties": False,
}


# Each tick is one simulated second. Stop requesting actions at the configured
# tick count. The runner's upper bound accommodates every legal initial state.
BINDING = {"entrypoint": "build", "unit": "s", "operation": OPERATION, "gateway": OPERATION, "horizon": 100,
           "event_sources": {EVENT: "queue.tick"}}


class Queue:
    time = 0.0

    def __init__(self, arrivals, ticks):
        self.arrivals = arrivals
        self.ticks = ticks
        self.capacity = 1
        self.completed = 0
        self.backlog = 0
        self.waiting = 0
        self.tick = 0
        self.events = []

    def describe(self):
        from simcraft_worlds.workbench import SessionContract

        return SessionContract("scheduled_queue", inputs={"capacity": "event"}, outputs={"tick": "event"})

    def initialize(self, at=0.0):
        self.time = at
        return []

    def next_boundary(self):
        return float(self.tick + 1) if self.tick < self.ticks else None

    def acceptance_time(self, requested):
        return requested

    def react(self, at, batch):
        for item in batch:
            self.capacity = item.value
        return []

    def advance_to(self, target):
        from simcraft_worlds.workbench import Publication

        self.time = target
        if target != self.next_boundary():
            return []
        self.tick += 1
        if self.tick == 1:
            self.backlog = self.arrivals
        served = min(self.capacity, self.backlog)
        self.completed += served
        self.backlog -= served
        self.waiting += self.backlog

        state = self.inspect()
        self.events.append(state)
        return [Publication("tick", state)]

    def inspect(self, binding=None):
        return {"completed": self.completed, "backlog": self.backlog, "waiting": self.waiting}

    def close(self):
        pass


def build(initial=None, *, external=False, capacity=1):
    """Use one decision boundary for standalone, batch and interactive runs."""
    from simcraft_worlds.workbench import Coordinator, DecisionGateway, PortSpec, PreparedDecision, Publication

    initial = INITIAL if initial is None else initial
    if (not isinstance(initial, dict) or set(initial) != set(INITIAL)
            or any(type(value) is not int or not 1 <= value <= 100 for value in initial.values())):
        raise ValueError("Expected integer arrivals and ticks from 1 through 100.")
    if type(capacity) is not int or capacity not in (1, 2):
        raise ValueError("Expected capacity 1 or 2.")

    def prepare(action, request):
        if type(action) is not int or action not in (1, 2):
            raise ValueError("Expected capacity 1 or 2.")
        return PreparedDecision((Publication("choose", action),))

    runtime = Coordinator()
    queue = runtime.add_session("queue", Queue(initial["arrivals"], initial["ticks"]))
    dispatcher = DecisionGateway(
        OPERATION, inputs={"tick": "event"}, outputs={"choose": "event"}, external=external,
        trigger=lambda *_: queue.tick < queue.ticks, observe=lambda _: queue.inspect(),
        policy=lambda request: capacity, prepare=prepare,
    )
    runtime.add_session("dispatcher", dispatcher)
    runtime.bind("queue.capacity", "queue", "capacity", spec=PortSpec(kind="event", schema=CAPACITY_SCHEMA))
    runtime.bind("queue.tick", "queue", "tick", spec=PortSpec(kind="event", schema=OBSERVATION_SCHEMA))
    runtime.bind("dispatcher.tick", "dispatcher", "tick")
    runtime.bind("dispatcher.choose", "dispatcher", "choose", spec=PortSpec(kind="event", schema=CAPACITY_SCHEMA))
    runtime.connect("queue.tick", "dispatcher.tick")
    runtime.connect("dispatcher.choose", "queue.capacity")
    return runtime


def finish(runtime):
    """Return only completed ticks. The external runner stamps each request."""
    queue = runtime.sessions["queue"]
    return {"metrics": queue.inspect(), "events": [dict(row) for row in queue.events]}
