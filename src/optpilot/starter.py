"""A wheel-contained, offline first experiment with no external dependencies."""

from __future__ import annotations

import json
import shlex
from importlib.resources import files
from pathlib import Path
import uuid

FILES = ("optpilot.experiment.yaml", "documents.json", "grading.py", "word_count.py", "bm25.py", "README.md")


def initialize(destination):
    """Create the starter in a new or empty directory without overwriting files."""
    path = Path(destination).expanduser()
    if path.is_symlink():
        raise ValueError("Choose a real directory, not a symbolic link.")
    path = path.absolute()
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise ValueError(
            f"Destination is not empty: {path}. Choose a new directory; existing files were not changed."
        )
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    written = []
    resource = files("optpilot").joinpath("_starter", "document_search")
    try:
        for name in FILES:
            target = path / name
            with target.open("xb") as handle:
                written.append(target)
                handle.write(resource.joinpath(name).read_bytes())
    except BaseException:
        for target in written:
            target.unlink()
        if created:
            path.rmdir()
        raise
    return path


def demo(destination):
    """Run the starter's explicit comparison; keep existing sources and history."""
    from . import experiment

    path = Path(destination).expanduser().absolute()
    if path.is_symlink():
        raise ValueError("Choose a real project directory, not a symbolic link.")
    if not path.exists() or (path.is_dir() and not any(path.iterdir())):
        initialize(path)
    store = path / ".optpilot" / "experiments"
    review = experiment.review(path, store, "compare-rankers")
    result = experiment.execute(store, review["id"], "run-" + str(uuid.uuid4()))
    return path, experiment.detail(store, result["id"])


def summary_lines(result, names):
    lines = [
        f"{result['title']}: {result['state']}",
        f"Trials: {result['completedTrials']} / {result['plannedTrials']}",
        f"Run: {result['id']}",
    ]
    for row in result["aggregates"]:
        label = names.get(row["candidateVersionId"], row["candidateVersionId"])
        metrics = ", ".join(f"{name}={stats['mean']:.4f}" for name, stats in sorted(row["metrics"].items()))
        lines.append(
            f"  {label}: {metrics or 'No scored trials'} ({row['validTrials']}/{row['totalTrials']} scored)"
        )
    return lines


def register(commands):
    init = commands.add_parser("init", help="Create a small offline document-ranking experiment")
    init.add_argument("directory", type=Path, help="New or empty project directory")
    init.set_defaults(handler=initialize_command)
    run = commands.add_parser("demo", help="Create and run the offline starter, or rerun its authored study")
    run.add_argument("directory", nargs="?", default=Path("optpilot-demo"), type=Path)
    run.add_argument("--json", action="store_true", help="Print the full result as JSON")
    run.set_defaults(handler=demo_command)


def initialize_command(args):
    path = initialize(args.directory)
    print(f"Created {path}\nRun: optpilot demo {shlex.quote(str(path))}")
    return 0


def demo_command(args):
    from ._experiment_store import database, version_info

    path, result = demo(args.directory)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    else:
        with database(path / ".optpilot" / "experiments") as db:
            names = {row["id"]: version_info(row)["name"] for row in db.execute("SELECT * FROM versions")}
        print("\n".join(summary_lines(result, names)))
        print(
            f"\nProject: {path}\nEvidence: optpilot experiment detail --project {shlex.quote(str(path))} {result['id']}"
        )
        print(
            f"Report: optpilot experiment report --project {shlex.quote(str(path))} {result['id']} --output comparison.html"
        )
    return int(result["state"] != "succeeded")
