"""Run frozen and edited versions of one dispatch rule in a new ledger."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def execute_example(output):
    catalog = Path(__file__).resolve().parent
    output = output.resolve()
    output.mkdir()
    project = output / "project"
    project.mkdir()
    for filename in (
        "optpilot.experiment.yaml", "grading.py", "policies.py",
        "LICENSE-ASTERIA.txt", "SOURCE_PROVENANCE.md", "THIRD_PARTY_NOTICES.md",
        "source-manifest.json",
    ):
        shutil.copyfile(catalog / filename, project / filename)
    shutil.copytree(
        catalog / "simulator", project / "simulator",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    source = project / "revised_dispatch.py"
    shutil.copyfile(project / "policies.py", source)
    manifest = project / "optpilot.experiment.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "\nstudies:",
            "\n  - id: review-walkthrough\n"
            "    name: Review walkthrough\n"
            "    format: program\n"
            "    entrypoint: revised_dispatch.py:travel_first\n\nstudies:",
            1,
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "OPTPILOT_RESOURCE_STORE": str(output / "resources"),
        "OPTPILOT_DATA_DIR": str(output / "data"),
    }

    def command(filename, *args):
        result = subprocess.run(
            [sys.executable, "-m", "optpilot", "experiment", *args,
             "--project", str(project), "--store", str(output / "ledger")],
            env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        (output / filename).write_text(result.stdout, encoding="utf-8")
        result.check_returncode()
        return json.loads(result.stdout)

    selection = (
        "--instance", "normal-demand", "--candidate", "review-walkthrough",
        "--metric", "throughput_per_hour", "--direction", "maximize",
        "--repetitions", "1", "--seed", "0",
    )
    original = command("original-review.json", "review", *selection)
    before = source.read_bytes()
    if before.count(b"+ 35 * abs(") != 1:
        raise ValueError("Expected the original cross-floor distance weight of 35.")
    after = before.replace(b"+ 35 * abs(", b"+ 15 * abs(")
    source.write_bytes(after)
    revised = command("revised-review.json", "review", *selection)

    for field in ("taskVersionIds", "instanceVersionIds", "environmentVersionIds"):
        if original[field] != revised[field]:
            raise ValueError(f"Comparison changed the fixed input {field}.")
    if original["candidateVersionIds"] == revised["candidateVersionIds"]:
        raise ValueError("The review should save a new Candidate version.")

    results = []
    for label, value, review, expected in (
        ("original", 35, original, before), ("revised", 15, revised, after),
    ):
        run = command(f"{label}-run.json", "run", "--review", review["id"],
                      "--run-id", f"{label}-walkthrough")
        trial, = run["trials"]
        candidate, = review["candidateVersionIds"]
        if run["state"] != "succeeded" or trial["candidateVersionId"] != candidate:
            raise ValueError(f"{label} did not execute its reviewed Candidate.")
        record = command(f"{label}-source.json", "version-file", candidate, source.name)
        if record["content"].encode("utf-8") != expected:
            raise ValueError(f"{label} lost its reviewed source bytes.")
        metrics = trial["metrics"]
        results.append({
            "run": run["id"],
            "review": review["id"],
            "candidateVersion": candidate,
            "sourceSha256": record["sha256"],
            "crossFloorWeight": value,
            "seed": trial["seed"],
            "shipped": metrics["shipped"],
            "onTime": metrics["shipped"] - metrics["late_shipments"],
            "endingWip": metrics["wip"],
            "congestionSeconds": metrics["congestion_seconds"],
        })

    if results[0]["seed"] != results[1]["seed"]:
        raise ValueError("The two trials should use the same derived seed.")
    summary = {"instanceVersion": original["instanceVersionIds"][0], "results": results}
    rendered = json.dumps(summary, indent=2)
    (output / "comparison.json").write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for both runs and their frozen source")
    execute_example(parser.parse_args().output)
