"""Translate OptPilot's one batch call to a fresh SimCraft run."""

import hashlib
from importlib import metadata, util
import json
from pathlib import Path
import platform
import sys


VERSION = "0.2.0a1"
REVISION = f"pypi:simcraft-worlds@{VERSION}"
SDK_SHA256 = "d4b5e280f2438c28150bb269b4d0a4f5fd5f19e0da5d5bbcde86c8e5fd0001b1"


def installed_sdk():
    """Check the package contents from the pinned release wheel before importing it."""
    try:
        distribution = metadata.distribution("simcraft-worlds")
    except metadata.PackageNotFoundError as error:
        raise RuntimeError(f"Install simcraft-worlds=={VERSION} from PyPI in this interpreter.") from error
    package = Path(distribution.locate_file("simcraft_worlds"))
    paths = (path for path in package.rglob("*") if path.is_file() and path.suffix != ".pyc")
    digest = hashlib.sha256()
    # The release was pinned in case-sensitive component order. WindowsPath
    # compares names case-insensitively, which changes the order of the guide.
    for path in sorted(paths, key=lambda item: item.relative_to(package).parts):
        name = path.relative_to(package.parent).as_posix()
        digest.update(name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    if distribution.version != VERSION or digest.hexdigest() != SDK_SHA256:
        raise RuntimeError(f"Installed SimCraft SDK does not match revision {REVISION}.")
    spec = util.find_spec("simcraft_worlds")
    if not spec or not spec.origin or Path(spec.origin).resolve() != (package / "__init__.py").resolve():
        raise RuntimeError("The interpreter is loading SimCraft from outside the checked installation.")
    return {"revision": REVISION, "distribution": distribution.version, "sdk_sha256": digest.hexdigest(),
            "python": platform.python_version(), "dependencies": {name: metadata.version(name) for name in ("numpy", "jsonschema")},
            "capabilities": {"mode": "create", "operation": "evaluate", "clock_mode": "autonomous", "control": None,
                             "extensions": {}}}


def evaluate(value):
    installed_sdk()
    from model import build

    if not isinstance(value, dict) or set(value) != {"initial", "arguments"}:
        raise ValueError("Expected initial and arguments.")
    initial, arguments = value["initial"], value["arguments"]
    if not isinstance(initial, dict):
        raise ValueError("Expected integer arrivals and ticks from 1 through 100.")
    if not isinstance(arguments, dict) or set(arguments) != {"capacity"}:
        raise ValueError("Expected capacity 1 or 2.")
    runtime = build(initial, capacity=arguments["capacity"])
    try:
        runtime.initialize()
        observation = runtime.run_until(float(initial["ticks"]))
        if not observation["synchronized"] or runtime.pending_decision:
            raise RuntimeError("The model did not reach its declared end time.")
        return observation["sessions"]["queue"]["state"]
    finally:
        runtime.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--capabilities"]:
        print(json.dumps(installed_sdk(), allow_nan=False))
    elif not sys.argv[1:]:
        print(json.dumps(evaluate(json.load(sys.stdin)), allow_nan=False))
    else:
        raise SystemExit("Usage: worker.py [--capabilities]")
