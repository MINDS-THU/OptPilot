"""Coverage-aware, descriptive comparisons and bounded runtime receipt summaries."""

from collections import defaultdict
import hashlib
import json
import math
from statistics import mean


def runtime_summary(result, *, max_environments=32):
    from ._runtime_receipt import validate

    groups = {}
    counts = {
        "attemptsWithReceipt": 0,
        "attemptsWithoutReceipt": 0,
        "generationsWithReceipt": 0,
        "generationsWithoutReceipt": 0,
        "invalidReceipts": 0,
        "omittedEnvironmentRecords": 0,
    }
    records = (("attempts", attempt) for trial in result["trials"] for attempt in trial.get("attempts", []))

    def collect(kind, record):
        receipt = record.get("runtimeReceipt")
        if receipt is None:
            counts[kind + "WithoutReceipt"] += 1
            return
        try:
            validate(receipt)
        except (ValueError, TypeError, KeyError):
            counts["invalidReceipts"] += 1
            counts[kind + "WithoutReceipt"] += 1
            return
        counts[kind + "WithReceipt"] += 1
        observed = {key: value for key, value in receipt.items() if key not in {"id", "capturedAt", "role"}}
        fingerprint = hashlib.sha256(
            json.dumps(observed, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if fingerprint not in groups:
            if len(groups) >= max_environments:
                counts["omittedEnvironmentRecords"] += 1
                return
            groups[fingerprint] = {
                "fingerprint": fingerprint,
                "sampleReceipt": receipt,
                "attempts": 0,
                "generations": 0,
                "firstObservedAt": receipt["capturedAt"],
                "lastObservedAt": receipt["capturedAt"],
            }
        group = groups[fingerprint]
        group[kind] += 1
        group["firstObservedAt"] = min(group["firstObservedAt"], receipt["capturedAt"])
        group["lastObservedAt"] = max(group["lastObservedAt"], receipt["capturedAt"])

    for kind, record in records:
        collect(kind, record)
    for record in result["generations"]:
        collect("generations", record)
    return {
        **counts,
        "environments": list(groups.values()),
        "environmentLimit": max_environments,
        "note": "A sample receipt represents each observed environment; raw evidence retains individual receipts. "
        "Distribution metadata is bounded and does not prove identical loaded code or external services.",
    }


def matched_comparisons(result, *, max_comparisons=100):
    """Pair only explicit instance/repetition/seed coordinates, excluding ambiguity.

    These are descriptive paired deltas, not confidence intervals or independent
    observations. Missing seeds in imported data are never filled from a review.
    """
    selected = result.get("candidateVersionIds", [])
    baseline = (
        selected[0] if selected else next((trial["candidateVersionId"] for trial in result["trials"]), None)
    )
    groups = defaultdict(dict)
    ambiguous = defaultdict(set)
    missing_coordinates = 0
    for trial in result["trials"]:
        if trial["state"] != "succeeded" or not trial["metrics"]:
            continue
        if type(trial.get("seed")) is not int or type(trial.get("repetition")) is not int:
            missing_coordinates += 1
            continue
        coordinate = trial["instanceVersionId"], trial["repetition"], trial["seed"]
        for metric, value in trial["metrics"].items():
            key = trial["candidateVersionId"], trial["taskVersionId"], metric
            if coordinate in groups[key]:
                ambiguous[key].add(coordinate)
            groups[key][coordinate] = value
    rows, omitted = [], 0
    for (candidate, task, metric), values in sorted(groups.items()):
        if candidate == baseline:
            continue
        key = candidate, task, metric
        base_key = baseline, task, metric
        base = groups.get(base_key, {})
        candidates = values.keys() - ambiguous[key]
        baselines = base.keys() - ambiguous[base_key]
        matched = candidates & baselines
        row = {
            "baselineVersionId": baseline,
            "candidateVersionId": candidate,
            "taskVersionId": task,
            "metric": metric,
            "matchedCases": len(matched),
            "baselineScoredCases": len(baselines),
            "candidateScoredCases": len(candidates),
            "ambiguousCoordinates": len(ambiguous[key] | ambiguous[base_key]),
        }
        if matched:
            deltas = [values[coordinate] - base[coordinate] for coordinate in sorted(matched)]
            if all(math.isfinite(value) for value in deltas):
                row.update(meanDelta=mean(deltas), minDelta=min(deltas), maxDelta=max(deltas))
            else:
                row["deltaUnavailable"] = "outside-finite-range"
        if len(rows) < max_comparisons:
            rows.append(row)
        else:
            omitted += 1
    return {
        "baselineVersionId": baseline,
        "comparisons": rows,
        "omittedComparisons": omitted,
        "scoredTrialsWithoutPairingCoordinates": missing_coordinates,
        "note": "Candidate minus baseline on identical instance versions, repetition numbers and recorded seeds. "
        "Missing scores and ambiguous duplicate coordinates are excluded. A positive delta is better only "
        "for a maximize metric. These descriptive differences are not a significance test; repeated cases may be correlated.",
    }
