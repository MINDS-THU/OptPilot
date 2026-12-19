"""Generate the timeline fixture for the reporting-agent engineering note.

Run the catalog study, then pass its report.json to this script. Use --check
to verify an existing fixture. The report must include trial evidence.
"""

import argparse
import json
from pathlib import Path


FIXTURE = Path(__file__).resolve().parents[1] / "src/components/AgentWorkflowEvidence/burst.json"
REQUEST_ID = "r02"


def extract(report):
    if report["schema"] != "optpilot.comparison-report.v1" or not report["includesEvidence"]:
        raise ValueError("Expected an OptPilot comparison report with evidence.")
    study = report["reviewedConfiguration"]
    trials = report["trials"]
    if not (
        report["run"]["state"] == "succeeded"
        and len(trials) == report["run"]["completedTrials"] == study["plannedTrials"]
        and all(trial["state"] == "succeeded" for trial in trials)
    ):
        raise ValueError("Use a report in which all planned trials succeeded.")

    matched = [
        trial for trial in trials
        if trial["evidence"]["case"] == "burst"
        and trial["evidence"]["candidate"]["priority"] == "arrival"
        and trial["evidence"]["candidate"]["retry_limit"] == 0
    ]
    variants = {trial["evidence"]["candidate"]["workflow"]: trial for trial in matched}
    if len(matched) != 2 or set(variants) != {"separate", "combined"}:
        raise ValueError("Expected one burst trial for each workflow.")
    separate, combined = (variants[key] for key in ("separate", "combined"))
    for key in ("instanceVersionId", "taskVersionId", "seed"):
        if separate[key] != combined[key]:
            raise ValueError(f"Burst trials differ in {key}.")
    evidence = separate["evidence"]
    for key in ("requests", "pool_limits", "active_limit"):
        if evidence[key] != combined["evidence"][key]:
            raise ValueError(f"Burst trials differ in {key}.")

    requests = evidence["requests"]
    request, = (item for item in requests if item["identity"] == REQUEST_ID)
    result = {
        "study": {
            "reviewId": report["run"]["reviewId"],
            "instanceVersionId": separate["instanceVersionId"],
            "trialCount": len(trials),
        },
        "case": {
            "requestCount": len(requests),
            "activeLimit": evidence["active_limit"],
            "poolLimits": evidence["pool_limits"],
        },
        "request": {"id": REQUEST_ID, "arrival": request["arrival"], "deadline": request["deadline"]},
    }
    for name, trial in variants.items():
        evidence = trial["evidence"]
        calls = evidence["calls"]
        outcomes = evidence["outcomes"]
        outcome, = (item for item in outcomes if item["id"] == REQUEST_ID)
        metrics = {
            "tool_attempts": len(calls),
            "on_time_results": sum(item["on_time"] for item in outcomes),
            "valid_results": sum(item["valid"] for item in outcomes),
        }
        if len(outcomes) != len(requests) or any(trial["metrics"][key] != value for key, value in metrics.items()):
            raise ValueError("Trial metrics disagree with the recorded calls or outcomes.")
        if not outcome["valid"] or outcome["deadline"] != request["deadline"]:
            raise ValueError("Example request did not produce the expected type of outcome.")
        result[name] = {
            "trialId": trial["id"],
            "finish": outcome["finish"],
            "calls": [{key: call[key] for key in ("tool", "start", "finish")}
                      for call in calls if call["id"] == REQUEST_ID],
            **metrics,
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    content = json.dumps(extract(json.loads(args.report.read_text(encoding="utf-8"))),
                         indent=2, sort_keys=True) + "\n"
    if args.check:
        if FIXTURE.read_text(encoding="utf-8") != content:
            parser.exit(1, f"{FIXTURE} does not match the report.\n")
    else:
        FIXTURE.write_text(content, encoding="utf-8")
