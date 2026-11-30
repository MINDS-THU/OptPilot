#!/usr/bin/env python3
"""Reproducible synthetic ledger benchmark; no model, worker or network calls.

Run from an installed Core environment or a checkout with PYTHONPATH=src.
The default cases contain 1,000/10,000 runs and 10,000/100,000 trials. Add
--large-run to measure one run with 100,000 retained trial records as well.
"""

from __future__ import annotations

import argparse
import json
import platform
import sqlite3
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from optpilot import experiment
from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._experiment_store import database, encode, transaction


def seed(store, runs, trials_per_run=10):
    """Write deterministic valid record shapes; measured scores are synthetic."""
    with database(store) as db, transaction(db):

        def version(key, kind, dependencies=(), **extra):
            spec = dict(id=key, kind=kind, name=key, dependencies=list(dependencies), fileRefs={}, **extra)
            db.execute(
                "INSERT INTO versions(id,artifact,revision,spec) VALUES (?,?,1,?)", (key, key, encode(spec))
            )

        version("environment", "environment")
        version("task", "task", ["environment"], decisionContract={"format": "parameters"}, metrics=["score"])
        # Distinct instances make every trial's unique run/candidate/instance/repetition coordinate valid.
        instances = [f"instance-{i:06}" for i in range(trials_per_run)]
        for key in instances:
            version(key, "instance", ["task"])
        version("suite", "suite", instances)
        for number in range(runs):
            run = f"run-{number:06}"
            candidate = f"candidate-{number:06}"
            version(candidate, "candidate", format="parameters")
            study = dict(
                id=f"review-{number:06}",
                title=f"Comparison {number:06}",
                runner="trusted-local-python",
                candidateVersionIds=[candidate],
                taskVersionIds=["task"],
                environmentVersionIds=["environment"],
                instanceVersionIds=instances,
                suiteVersionIds=["suite"],
                repetitions=1,
                plannedTrials=trials_per_run,
                generationBudget=0,
                seed=0,
                retries=0,
                timeoutSeconds=60,
                metric="score",
                direction="maximize",
                usedVersionIds=[candidate, "task", "environment", "suite", *instances],
            )
            db.execute("INSERT INTO reviews VALUES (?,?)", (study["id"], encode(study)))
            # Many equal timestamps exercise the stable ID tiebreaker.
            created = f"2026-01-{1 + number // 1000:02}T00:00:00.000+00:00"
            db.execute(
                "INSERT INTO runs(id,review,state,created,finished) VALUES (?,?,'succeeded',?,?)",
                (run, study["id"], created, created),
            )
            records = []
            for ordinal, instance in enumerate(instances):
                trial_id = f"{run}-trial-{ordinal:06}"
                trial = dict(
                    id=trial_id,
                    candidateVersionId=candidate,
                    taskVersionId="task",
                    instanceVersionId=instance,
                    repetition=1,
                    seed=ordinal,
                    state="succeeded",
                    metrics={"score": (ordinal % 7) / 7},
                    evidence={"note": "synthetic retained evidence"},
                    attempts=[{"number": 1, "state": "succeeded", "evidence": {"log": "synthetic"}}],
                    usedVersionIds=[candidate, instance, "task", "environment", "suite"],
                )
                records.append((trial_id, run, candidate, instance, 1, encode(trial)))
                if len(records) == 1000:
                    db.executemany("INSERT INTO trials VALUES (?,?,?,?,?,?)", records)
                    records.clear()
            db.executemany("INSERT INTO trials VALUES (?,?,?,?,?,?)", records)


def measure(call, repetitions):
    timings, size = [], 0
    for _ in range(repetitions):
        start = perf_counter()
        result = call()
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
        timings.append((perf_counter() - start) * 1000)
        size = len(payload)
    return {
        "firstMs": round(timings[0], 3),
        "medianMs": round(statistics.median(timings), 3),
        "maxMs": round(max(timings), 3),
        "payloadBytes": size,
        "samples": repetitions,
    }


def benchmark(runs, trials_per_run, repetitions, include_full):
    with tempfile.TemporaryDirectory(prefix="optpilot-query-benchmark-") as temporary:
        store = Path(temporary) / "records"
        start = perf_counter()
        seed(store, runs, trials_per_run)
        result = {
            "runs": runs,
            "trials": runs * trials_per_run,
            "versions": runs + trials_per_run + 3,
            "seedSeconds": round(perf_counter() - start, 3),
            "databaseBytes": sum(path.stat().st_size for path in store.glob("experiments.sqlite3*")),
        }
        latest = f"run-{runs - 1:06}"
        result["history50"] = measure(lambda: experiment.history(store), repetitions)
        result["graph50"] = measure(lambda: experiment.graph_page(store), repetitions)
        result["focusedGraph"] = measure(lambda: experiment.graph_page(store, focus_run=latest), repetitions)
        result["focusedVersion"] = measure(
            lambda: experiment.graph_page(store, focus_version=f"candidate-{runs - 1:06}"), repetitions
        )
        result["trials50"] = measure(lambda: experiment.trial_page(store, latest), repetitions)
        result["summary"] = measure(lambda: experiment.summary(store, latest), repetitions)
        result["selectedTrial"] = measure(
            lambda: experiment.trial_evidence(store, latest, latest + "-trial-000000"), repetitions
        )
        result["versions100"] = measure(lambda: experiment.version_page(store), repetitions)
        first = experiment.history(store)
        if first["nextCursor"]:
            result["historyNext50"] = measure(
                lambda: experiment.history(store, cursor=first["nextCursor"]), repetitions
            )
        if include_full:
            # Compatibility export is deliberately measured only once.
            result["fullGraphExport"] = measure(lambda: experiment.graph(store), 1)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, nargs="+", default=[1000, 10000])
    parser.add_argument("--trials-per-run", type=int, default=10)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--large-run", action="store_true")
    parser.add_argument("--include-full", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if min(*args.runs, args.trials_per_run, args.repetitions) < 1:
        parser.error("Counts must be positive.")
    result = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "schemaVersion": EXPERIMENT_SCHEMA.version,
        "platform": platform.system(),
        "architecture": platform.machine(),
        "method": "Wall time includes opening/validating the store, projection and JSON serialization. Synthetic local temporary SQLite stores; no service calls.",
        "cases": [
            benchmark(runs, args.trials_per_run, args.repetitions, args.include_full) for runs in args.runs
        ],
    }
    if args.large_run:
        result["cases"].append(benchmark(1, 100000, args.repetitions, False))
    rendered = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
