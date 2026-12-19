"""Run the fixed tool workflow study and retain the reviewed evidence."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


PROJECT = Path(__file__).resolve().parent


def run(output):
    output = output.expanduser().resolve()
    output.mkdir(parents=True)
    env = {
        **os.environ,
        "OPTPILOT_DATA_DIR": str(output / "data"),
        "OPTPILOT_RESOURCE_STORE": str(output / "resources"),
    }

    def command(*args, capture=True):
        return subprocess.run(
            [sys.executable, "-m", "optpilot", "experiment", *args,
             "--store", str(output / "ledger")],
            check=True, capture_output=capture, text=True, encoding="utf-8", env=env,
        )

    def record(filename, *args):
        result = command(*args).stdout
        (output / filename).write_text(result, encoding="utf-8")
        return json.loads(result)

    review = record("review.json", "review", "--project", str(PROJECT), "--study", "compare-workflows")
    measured = record("run.json", "run", "--project", str(PROJECT), "--review", review["id"],
                      "--run-id", "workflow-evaluation")
    if measured["state"] != "succeeded" or measured["completedTrials"] != review["plannedTrials"]:
        raise RuntimeError(f"Inspect trial states in {output / 'run.json'}.")
    for suffix in ("json", "html"):
        command("report", measured["id"], "--output", str(output / f"report.{suffix}"),
                "--include-evidence", capture=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new path for the ledger and result files")
    run(parser.parse_args().output)
