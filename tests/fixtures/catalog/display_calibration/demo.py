"""Run the self-contained display workbench walkthrough with OptPilot Core."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
from statistics import mean
import sys
import tempfile
from uuid import uuid4

from optpilot import experiment
from optpilot import experiment_resource_plan as plans
from optpilot import experiment_resources as registry

from bench_client import BenchClient, Busy


def write_text(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(value)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def mirror_status(bench):
    status = bench.status()
    # The local registry subtracts its own holds. Subtract other actors here only.
    allowed = max(0, min(status["capacity"], status["teamLimit"]) - status["otherActive"])
    supply = registry.register({
        "id": status["deviceId"], "name": status["deviceName"], "capability": status["deviceId"],
        "unit": status["unit"], "mode": "capacity", "provider": "managed", "capacity": allowed,
        "location": "Local simulated workbench", "owner": "Display calibration tutorial",
        "note": "Synced from MCP status. The device checks its own reservations before each measurement.",
    })
    return {"observedAt": datetime.now(timezone.utc).isoformat(), "device": status,
            "registeredCapacity": supply["capacity"], "registryAvailable": supply["available"]}


def summarize(store, run_id):
    detail = experiment.detail(store, run_id)
    versions = {v["id"]: v for v in experiment.graph(store)["versions"]}
    if detail["state"] != "succeeded" or not detail["trials"]:
        failures = [t.get("attempts", []) for t in detail["trials"] if t["state"] != "succeeded"]
        raise RuntimeError(f"Run finished in state {detail['state']}. {detail.get('error', '')} {failures}")
    rows = []
    for trial in detail["trials"]:
        evidence = trial["evidence"]
        lease = evidence["reservation"]["leaseId"]
        if not (lease == evidence["measurement"]["leaseId"] == evidence["release"]["leaseId"]):
            raise RuntimeError("The instrument reservation, reading and release have different lease IDs.")
        rows.append({"candidate": versions[trial["candidateVersionId"]]["name"], "target": evidence["target"],
                     "readings": evidence["readings"], "rgb_mae": trial["metrics"]["rgb_mae"],
                     "trialId": trial["id"], "evidence": evidence})
    if len({row["evidence"]["measurement"]["readingId"] for row in rows}) != len(rows):
        raise RuntimeError("Multiple trials reference the same instrument reading.")
    return rows, detail["resourceUsage"]


def report(result):
    before = result["discovery"]["device"]
    occupied = result["occupied"]["device"]
    after = result["after"]["device"]
    lines = [
        "# Display calibration report", "",
        "The simulated colorimeter compares two sets of RGB gains at two gray levels.",
        "Lower mean absolute error is better.", "",
        "## Instrument and run", "",
        f"1. MCP reports {before['capacity']} physical channels and a team limit of {before['teamLimit']} seat.",
        f"2. A colleague reserves the team seat. Physical channels still free: {occupied['free']}. "
        f"Team seats available: {occupied['policyAvailable']}. The instrument rejects a second "
        f"reservation and the OptPilot run waits with {result['waiting']['completedTrials']} completed trials.",
        f"3. The colleague releases the seat. OptPilot resumes the original run and "
        f"takes {len(result['measurements'])} measurements.",
        f"4. The final device check shows {after['active']} active reservations "
        f"and {after['policyAvailable']} available team seat.", "",
        "## Measurements", "",
        "| Candidate | Target RGB | Measured RGB | Mean absolute error |",
        "| --- | --- | --- | ---: |",
    ]
    for row in result["measurements"]:
        lines.append(f"| {row['candidate']} | {row['target']} | {row['readings']} | {row['rgb_mae']:.3f} |")
    lines.extend(["", "Average across the two gray levels", ""])
    for name, value in result["meanErrors"].items():
        lines.append(f"- {name} **{value:.3f}**")
    lines.extend([
        "", "## Inspect the records", "",
        f"- Run ID: `{result['runId']}`",
        f"- Review ID: `{result['reviewId']}`",
        "- Each trial records the instrument reservation, reading and release in its evidence.",
        "- [Instrument receipts and allocations](calibration-results.json)", "",
        "The compensated gains were chosen using the known bias of this simulated display.",
    ])
    return "\n".join(lines) + "\n"


def walkthrough(root, prepare_only, step):
    local = root / ".demo"
    store = root / ".optpilot" / "experiments"
    os.environ["OPTPILOT_RESOURCE_STORE"] = str(local / "registry")
    database = local / "workbench.sqlite3"
    write_json(root / "connection.json", {"database": str(database)})
    with BenchClient(database) as bench:
        interface = {"resources": [r["uri"] for r in bench.resources()], "tools": [t["name"] for t in bench.tools()]}
        discovery = mirror_status(bench)
        review = experiment.review(root, store, "calibration")
        if prepare_only:
            print(f"Instrument synchronized. Review ID: {review['id']}")
            return
        run_id = "run-calibration-" + uuid4().hex
        if discovery["device"]["active"]:
            raise RuntimeError("The simulated instrument has an active reservation. Run --prepare to refresh its status or wait for its release.")
        device = discovery["device"]
        print(f"Connected to {device['deviceName']}. Physical channels: {device['capacity']}. "
              f"Team seat limit: {device['teamLimit']}.", flush=True)
        if step:
            input("Press Enter to simulate a colleague reserving the team seat.")
        visitor = bench.reserve("colleague-" + uuid4().hex, caller="other")
        try:
            occupied = mirror_status(bench)
            blocked_plan = plans.preview_plan(store, review["id"])
            if blocked_plan["ready"]:
                raise RuntimeError("The resource plan shows a seat available while the colleague holds it.")
            try:
                unexpected = bench.reserve("probe-" + uuid4().hex)
            except Busy as error:
                rejection = str(error)
            else:
                bench.release(unexpected["leaseId"])
                raise RuntimeError("The instrument accepted a reservation above its reported team limit.")
            waiting = experiment.execute(store, review["id"], run_id)
            if waiting["state"] != "waiting" or waiting["completedTrials"]:
                raise RuntimeError(f"Expected the run to wait for the instrument. State: {waiting['state']}.")
            print(f"The instrument rejected a second reservation. Run {run_id} is waiting with 0 completed trials.", flush=True)
        finally:
            visitor_release = bench.release(visitor["leaseId"])
            available = mirror_status(bench)
        ready_plan = plans.preview_plan(store, review["id"])
        if not ready_plan["ready"]:
            raise RuntimeError("The run plan still has a resource gap after the instrument release.")
        print("The colleague released the seat. The original run can now resume.", flush=True)
        if step:
            input("Press Enter to measure both gray levels with each set of gains.")
        experiment.execute(store, review["id"], run_id)
        rows, usage = summarize(store, run_id)
        after = mirror_status(bench)
        result = {"simulated": True, "runId": run_id, "reviewId": review["id"], "mcpInterface": interface,
                  "discovery": discovery, "colleagueReservation": visitor, "occupied": occupied, "rejection": rejection,
                  "waiting": {"state": waiting["state"], "completedTrials": waiting["completedTrials"],
                              "reason": waiting.get("error"), "planId": blocked_plan["planId"]},
                  "colleagueRelease": visitor_release, "availableAfterRelease": available,
                  "readyPlanId": ready_plan["planId"], "after": after, "measurements": rows, "resourceUsage": usage,
                  "meanErrors": {name: mean(r["rgb_mae"] for r in rows if r["candidate"] == name)
                                 for name in dict.fromkeys(r["candidate"] for r in rows)}}
    write_json(root / "calibration-results.json", result)
    write_text(root / "calibration-report.md", report(result))
    print(report(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Refresh device status and review the experiment.")
    mode.add_argument("--step", action="store_true", help="Pause for Enter at each main step.")
    mode.add_argument("--auto", action="store_true", help="Run all steps without prompts.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    local = root / ".demo"
    local.mkdir(exist_ok=True)
    with (local / "walkthrough.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "Another calibration walkthrough is running.\n")
        walkthrough(root, args.prepare, args.step or (not args.auto and sys.stdin.isatty()))


if __name__ == "__main__":
    main()
