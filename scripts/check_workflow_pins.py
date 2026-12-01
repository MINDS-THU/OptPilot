"""Reject mutable third-party Action references in local workflow definitions."""

from pathlib import Path
import re
import sys

import yaml


def check(directory):
    failures = []

    def visit(value, path):
        if isinstance(value, dict):
            reference = value.get("uses")
            if reference is not None and not (
                isinstance(reference, str)
                and (reference.startswith("./")
                     or re.fullmatch(r"[A-Za-z0-9_./-]+@[0-9a-f]{40}", reference)
                     or re.fullmatch(r"docker://[^@\s]+@sha256:[0-9a-f]{64}", reference))
            ):
                failures.append(f"{path}: unpinned Action {reference!r}")
            for child in value.values():
                visit(child, path)
        elif isinstance(value, list):
            for child in value:
                visit(child, path)

    paths = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    if not paths:
        failures.append(f"{directory}: no workflows found")
    for path in paths:
        visit(yaml.safe_load(path.read_text(encoding="utf-8")), path)
    return failures


if __name__ == "__main__":
    failures = check(Path(sys.argv[1] if len(sys.argv) > 1 else ".github/workflows"))
    if failures:
        raise SystemExit("\n".join(failures))
    print("All external workflow Actions use immutable references.")
