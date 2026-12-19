"""Evaluate tool orchestration on fixed request schedules."""

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from heapq import heappop, heappush
from math import ceil

if __package__:
    from .toolkit import ALIASES, Tools, rows
else:
    from toolkit import ALIASES, Tools, rows


SERVICE_TICKS = {"resolve": 1, "aggregate": 3, "combined": 4}
POOL_LIMITS = {"resolve": 1, "aggregate": 2, "combined": 1}
ACTIVE_LIMIT = 2
RETRY_BACKOFF = 1


@dataclass(frozen=True)
class Request:
    identity: str
    arrival: int
    deadline: int
    alias: str
    start: str
    end: str


CASES = {
    "steady": ((0, 4, 8, 12, 16, 20, 24, 28), frozenset()),
    "burst": ((0, 0, 0, 0, 2, 2, 2, 4), frozenset()),
    "faults": (
        (0, 0, 2, 2, 3, 3, 5, 5),
        frozenset({("r01", "aggregate"), ("r01", "combined"), ("r05", "resolve"), ("r05", "combined")}),
    ),
}

# Each row is an authored request. All candidates see deadlines and inputs
# through the same task. The grader has the case's transient-failure tape.
REQUESTS = (
    ("blue-team", "2026-07-01", "2026-07-07", 14),
    ("green", "2026-07-03", "2026-07-05", 6),
    ("amber-team", "2026-07-05", "2026-07-08", 8),
    ("green-team", "2026-07-02", "2026-07-09", 7),
    ("unknown", "2026-07-01", "2026-07-09", 10),
    ("blue", "2026-07-02", "2026-07-05", 5),
    ("amber", "2026-07-01", "2026-07-04", 14),
    ("blue-team", "2026-07-07", "2026-07-09", 8),
)


@dataclass
class Work:
    request: Request
    operation: str
    ready: int
    attempt: int = 0
    account: str | None = None


def expected(request, usage):
    # The oracle checks the actual tool result by filtering source records
    # directly. It does not share SQL or read tool-produced aggregates.
    account = ALIASES.get(request.alias)
    if account is None:
        return None
    values = [units for who, day, units in usage if who == account and request.start <= day < request.end]
    return {"account": account, "rows": len(values), "units": sum(values)}


def evaluate(candidate, context):
    workflow = candidate["workflow"]
    priority = candidate["priority"]
    retry_limit = candidate["retry_limit"]
    if workflow not in {"combined", "separate"} or priority not in {"arrival", "deadline"}:
        raise ValueError("The requested workflow or admission policy is unknown.")
    if type(retry_limit) is not int or not 0 <= retry_limit <= 1:
        raise ValueError("Select zero or one retry per failed tool.")

    case = context["private"]["case"]
    arrivals, faults = CASES[case]
    requests = [
        Request(f"r{index:02}", arrival, arrival + slack, alias, start, end)
        for index, (arrival, (alias, start, end, slack)) in enumerate(zip(arrivals, REQUESTS, strict=True), 1)
    ]
    usage = rows()
    waiting = [Work(item, "combined" if workflow == "combined" else "resolve", item.arrival) for item in requests]
    active = []
    occupied = Counter()
    calls = []
    outcomes = []
    retries = 0
    # A conservative bound even if all work is fully serial with one retry at
    # every stage. If violated, fail the attempt instead of dropping any jobs.
    horizon = max(arrivals) + len(requests) * (2 * (max(SERVICE_TICKS.values()) * 2 + RETRY_BACKOFF)) + 1

    def finish(item, tick, status, result):
        valid = status == "reported" and result == expected(item, usage)
        outcomes.append({"id": item.identity, "finish": tick, "deadline": item.deadline, "status": status,
                         "result": result, "valid": valid, "on_time": valid and tick <= item.deadline,
                         "latency": tick - item.arrival})

    with closing(Tools(usage)) as tools:
        for tick in range(horizon + 1):
            while active and active[0][0] == tick:
                _, call_index, work = heappop(active)
                item, operation = work.request, work.operation
                record = calls[call_index]
                occupied[operation] -= 1
                if work.attempt == 1 and (item.identity, operation) in faults:
                    record["outcome"] = "transient_failure"
                    if work.attempt <= retry_limit:
                        work.ready = tick + RETRY_BACKOFF
                        waiting.append(work)
                        retries += 1
                    else:
                        finish(item, tick, "tool_failure", None)
                    continue
                if operation == "resolve":
                    account = tools.resolve(item.alias)
                    record.update(outcome="success", result=account)
                    if account is None:
                        finish(item, tick, "reported", None)
                    else:
                        waiting.append(Work(item, "aggregate", tick, account=account))
                else:
                    lookup = tools.combined if operation == "combined" else tools.aggregate
                    result = lookup(item.alias if operation == "combined" else work.account, item.start, item.end)
                    record.update(outcome="success", result=result)
                    finish(item, tick, "reported", result)
            eligible = [w for w in waiting if w.ready <= tick]
            eligible.sort(key=lambda w: (
                w.request.deadline if priority == "deadline" else w.request.arrival, w.request.identity, w.operation,
            ))
            for work in eligible:
                if len(active) >= ACTIVE_LIMIT:
                    break
                operation = work.operation
                if occupied[operation] >= POOL_LIMITS[operation]:
                    continue
                waiting.remove(work)
                occupied[operation] += 1
                work.attempt += 1
                completed = tick + SERVICE_TICKS[operation]
                heappush(active, (completed, len(calls), work))
                calls.append({"id": work.request.identity, "tool": operation, "attempt": work.attempt,
                              "start": tick, "finish": completed})
            if not active and not waiting:
                break
        if len(outcomes) != len(requests):
            raise RuntimeError("The evaluation exceeded its work bound.")
        executions = dict(sorted(tools.executions.items()))

    outcomes.sort(key=lambda report: report["id"])
    latencies = sorted(report["latency"] for report in outcomes)
    metrics = {
        "valid_results": sum(report["valid"] for report in outcomes),
        "on_time_results": sum(report["on_time"] for report in outcomes),
        "tool_attempts": len(calls),
        "retries": retries,
        "terminal_p95_ticks": latencies[ceil(0.95 * len(latencies)) - 1],
    }
    return {"metrics": metrics, "evidence": {
        "case": case, "active_limit": ACTIVE_LIMIT, "pool_limits": POOL_LIMITS,
        "tool_executions": executions,
        "requests": [vars(request) for request in requests],
        "candidate": candidate,
        "calls": calls, "outcomes": outcomes,
    }}
