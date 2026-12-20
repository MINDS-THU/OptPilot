"""Test-only manifest inputs for report and experiment bundle coverage."""

from pathlib import Path
import shutil

from optpilot import experiment

SOURCE = Path(__file__).resolve().parents[1] / "fixtures/catalog/document_search"


def copy_project(destination):
    return shutil.copytree(SOURCE, destination)


def run_comparison(project, run_id="fixture-comparison"):
    store = project / ".optpilot" / "experiments"
    review = experiment.review(project, store, {
        "suiteIds": ["help-questions"],
        "candidateIds": ["word-count", "bm25"],
        "title": "Compare document rankers",
        "metric": "reciprocal_rank",
        "direction": "maximize",
    })
    experiment.execute(store, review["id"], run_id)
    return experiment.detail(store, run_id)
