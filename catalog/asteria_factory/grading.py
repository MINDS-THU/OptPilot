"""Run one dispatch candidate on one reproducible Asteria episode."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from simulator.model import (
    DECISION_PERIODS,
    DISPATCH_N,
    MOBILE_COUNT,
    TASK_SLOTS,
    Factory,
    advance_dispatch_episode,
)


class CandidatePolicy:
    def __init__(self, candidate):
        self.candidate = candidate
        self.assignments = 0
        self.charges = 0
        self.holds = 0

    def act(self, observation):
        public_observation = {
            key: value.tolist() if hasattr(value, "tolist") else value
            for key, value in observation.items()
        }
        action = self.candidate(public_observation)
        if type(action) is not int or not 0 <= action < DISPATCH_N:
            raise ValueError(f"Candidate must return an integer action in [0, {DISPATCH_N - 1}].")
        if not observation["action_mask"][action]:
            raise ValueError(f"Candidate selected unavailable action {action}.")
        if action == 0:
            self.holds += 1
        elif action <= MOBILE_COUNT * TASK_SLOTS:
            self.assignments += 1
        else:
            self.charges += 1
        return action


def evaluate(candidate, context):
    parameters = context["parameters"]
    demand = float(parameters["demand"])
    duration = int(context["environment"]["duration"])
    seed = int(context["seed"])
    policy = CandidatePolicy(candidate)
    root = Path(__file__).resolve().parent
    manifest_bytes = (root / "source-manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    for relative, expected in manifest["files"].items():
        digest = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        if digest != expected["sha256"]:
            raise ValueError(f"Source hash mismatch for {relative}.")
    factory = Factory(seed=seed, demand=demand, faults=True)
    advance_dispatch_episode(factory, 0, duration, policy.act)
    episode_metrics = factory.metrics()
    shipped = int(episode_metrics["shipped"])
    on_time = int(episode_metrics["on_time"])
    metrics = {
        "shipped": shipped,
        "throughput_per_hour": shipped * 3600 / duration,
        "on_time_pct": 100 * on_time / shipped if shipped else 0.0,
        "wip": int(episode_metrics["wip"]),
        "energy_kwh_estimate": float(episode_metrics["energy_kwh"]),
        "congestion_seconds": float(episode_metrics["congestion_seconds"]),
        "buffer_wait_seconds": float(episode_metrics["buffer_wait_seconds"]),
        "late_shipments": int(episode_metrics["late"]),
        "reworks": int(episode_metrics["reworks"]),
        "machine_faults": int(episode_metrics["faults"]),
    }
    if not all(math.isfinite(value) for value in metrics.values()):
        raise ValueError("Asteria returned a non-finite KPI.")
    return {
        "metrics": metrics,
        "evidence": {
            "seed": seed,
            "demand": demand,
            "duration_seconds": duration,
            "faults_enabled": True,
            "steps": len(range(0, duration, DECISION_PERIODS["dispatch"])),
            "policy_actions": {
                "assignments": policy.assignments,
                "charges": policy.charges,
                "holds": policy.holds,
            },
            "source_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        },
    }
