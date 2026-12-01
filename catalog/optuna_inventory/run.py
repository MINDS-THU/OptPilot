"""Run training, freeze its selected candidate, and evaluate a separate holdout."""

import argparse
import json
from pathlib import Path

from optpilot import experiment
from optpilot.comparison_report import export


def run(output):
    output = Path(output)
    # Refuse reuse: this demonstration must not silently mix an old search with
    # a newly selected winner or overwrite a comparison report.
    output.mkdir(parents=True, exist_ok=False)
    project, store = Path(__file__).resolve().parent, output / "records"
    review = experiment.review(project, store, "tune")
    training = experiment.execute(store, review["id"], "inventory-training")
    if training["state"] != "succeeded":
        raise RuntimeError(f"Training failed: {training.get('error', training['state'])}")
    baseline = review["candidateVersionIds"][0]
    eligible = [row for row in training["aggregates"] if row["validTrials"] == row["totalTrials"] == 3]
    winner = min(eligible, key=lambda row: (row["metrics"]["daily_cost"]["mean"], row["candidateVersionId"]))
    selected = winner["candidateVersionId"]
    candidates = list(dict.fromkeys([baseline, selected]))
    holdout_review = experiment.review(
        project,
        store,
        {
            "suiteIds": ["holdout"],
            "candidateIds": candidates,
            "metric": "daily_cost",
            "direction": "minimize",
            "repetitions": 1,
            "seed": 42,
            "title": "Frozen training selection on separate synthetic demand draws",
        },
    )
    holdout = experiment.execute(store, holdout_review["id"], "inventory-holdout")
    if holdout["state"] != "succeeded":
        raise RuntimeError(f"Holdout failed: {holdout.get('error', holdout['state'])}")
    export(store, training["id"], output / "training.html")
    export(store, holdout["id"], output / "holdout.html")
    summary = {
        "trainingRunId": training["id"],
        "holdoutRunId": holdout["id"],
        "baselineVersionId": baseline,
        "selectedVersionId": selected,
        "selectedParameters": experiment.version(store, selected)["definition"]["value"],
        "trainingSelectionMeanCost": winner["metrics"]["daily_cost"]["mean"],
        "holdout": holdout["aggregates"],
        "interpretation": "Descriptive synthetic demonstration; no claim of real-world or statistically significant improvement.",
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="A new directory for the ledger and reports"
    )
    print(json.dumps(run(parser.parse_args().output), indent=2))
