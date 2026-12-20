"""Compare two capacity schedules on one fixed queue instance."""

import argparse
import json
from pathlib import Path
import re
import sys

from optpilot import simcraft
from optpilot.definition_store import read_definition

from .define import schedules
from .run import INITIAL, define_interactive, run_interactive, scaffold, write_json
from .simulation import model


def compare(output, candidates, *, execute=False, image=None):
    """Register both Evaluations, then preview locally or explicitly run them."""
    if bool(image) != execute:
        raise ValueError("Use execute=True together with an immutable local Docker image ID.")
    if not isinstance(candidates, dict) or len(candidates) != 2:
        raise ValueError("Supply two named schedules.")
    for name, plan in candidates.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError("Use lowercase schedule names with letters, digits, underscores or hyphens.")
        if (not isinstance(plan, (list, tuple)) or len(plan) != INITIAL["ticks"]
                or any(type(x) is not int or x not in (1, 2) for x in plan) or plan.count(2) != 2):
            raise ValueError("Each schedule needs two 1s and two 2s.")
    if len({tuple(plan) for plan in candidates.values()}) != 2:
        raise ValueError("Supply two different schedules.")

    root = Path(output).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=False)
    store = root / "ledger"
    registrations = {}
    for name, plan in candidates.items():
        project = root / "plans" / name
        scaffold(project, interactive=True)
        registrations[name] = define_interactive(project, store, list(plan), label=name)
    for key in ("environment", "interface", "task", "instance"):
        if len({saved[key] for saved in registrations.values()}) != 1:
            raise RuntimeError(f"Both schedules must use the same {key} version.")

    rows = {}
    for name, registration in registrations.items():
        project = root / "plans" / name
        instance = read_definition(store, registration["instance"])["document"]["spec"]
        candidate = read_definition(store, registration["candidate"])["document"]["spec"]
        binding = candidate["implementations"][0]["bindings"]["controller"]
        capacities = binding["options"]["capacities"]
        if execute:
            print(f"Running {name} with capacities {capacities}. This may take a few minutes.", file=sys.stderr)
            result = run_interactive(project, image, "docker", store=store, registration=registration,
                                     run_id="queue-" + name, expected_capacities=capacities)
            metrics = result["report"]["rows"][0]["scores"][0]["value"]
            backlog = [event["payload"]["data"]["backlog"] for event in result["events"]]
            print(f"{name} completed {metrics['completed']} requests with {metrics['waiting']} s total wait.", file=sys.stderr)
        else:
            actions = iter(capacities)
            trace = simcraft.run(model, instance["parameters"], lambda state: next(actions))
            metrics = trace["metrics"]
            backlog = [event["backlog"] for event in trace["events"]]
        rows[name] = {"mode": "evaluation" if execute else "preview", "evaluation": registration["evaluation"],
                      "capacities": capacities, "backlog": backlog, "metrics": metrics}
    write_json(root / "comparison.json", rows)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", help="New directory for the definitions, ledger and comparison")
    parser.add_argument("--execute", action="store_true", help="Run the trusted queue Evaluations with Docker")
    parser.add_argument("--image", help="Immutable ID of a local Linux Docker image with python3")
    args = parser.parse_args()
    if args.execute != bool(args.image):
        parser.error("Supply --execute and --image together, or omit both for a preview.")
    print(json.dumps(compare(args.output, schedules(), execute=args.execute, image=args.image), indent=2))
