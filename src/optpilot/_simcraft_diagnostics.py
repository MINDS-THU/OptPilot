"""Read-only preflight for a Workbench declaration in the current interpreter."""

from importlib import metadata, util
from pathlib import Path
import re
import sys

from ._simcraft_project import _file
from ._simcraft_snapshot import _object, _read, capture


def _package(name):
    # Top-level specs only. Looking up a submodule would import its parent.
    module = name.replace("-", "_")
    try:
        dist = metadata.distribution(name)
        spec = util.find_spec(module)
        if not re.fullmatch(r"[0-9a-zA-Z.+-]{1,64}", dist.version or ""):
            raise ValueError
        if not spec or not spec.origin or (
            Path(spec.origin).resolve(strict=True)
            != Path(dist.locate_file(module + "/__init__.py")).resolve(strict=True)
        ):
            raise ValueError
    except metadata.PackageNotFoundError:
        code = "missing-metadata"
        reason = "Package metadata is missing in this Python."
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        code = "invalid-package"
        reason = "Check for an incomplete installation or a shadowed package in this Python."
    else:
        return {"name": name, "stage": "prepare", "status": "ok", "code": "package-found",
                "message": "Package metadata and module location match in this Python."}
    return {"name": name, "stage": "prepare", "status": "error", "code": code,
            "message": reason + " Select the project interpreter or prepare the workspace in Desktop."}


def _standalone(root, config):
    # The SDK loader imports Python. Here check only the CLI's required files.
    if "application" in config:
        raise ValueError
    module = _entrypoint(config.get("entrypoint"))
    source = module.with_suffix(".py")
    package = module / "__init__.py"
    if (root / source).exists() and (root / package).exists():
        raise ValueError
    _file(root, source if (root / source).exists() else package)
    playback = config.get("playback_view")
    if playback is not None:
        if not isinstance(playback, str) or Path(playback).suffix.lower() != ".html":
            raise ValueError
        _file(root, playback)


def _entrypoint(entry):
    if not isinstance(entry, str) or not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*:build", entry):
        raise ValueError
    module = Path(*entry.split(":")[0].split("."))
    if module.parts[0] in sys.stdlib_module_names | {"optpilot", "simcraft_worlds"}:
        raise ValueError
    return module


def workbench_checks(root, *, physics=False):
    """Surface prerequisites separately from trial and registration evidence."""
    checks = []
    if root is not None:
        try:
            config = _object(_read(root, "workbench.json", 1024 * 1024, {}))
            if "optpilot" in config:
                physics = True
                _entrypoint(config.get("entrypoint", "model:build"))
                snapshot = capture(root)
                if snapshot.live and not snapshot.interaction:
                    checks.append({
                        "name": "simcraft-interaction", "stage": "controls", "status": "warning",
                        "code": "missing-interaction",
                        "message": "Declare an interaction check to verify live driving before saving.",
                    })
                message = "The Desktop declaration and its listed files passed static checks."
            else:
                _standalone(root, config)
                message = "The standalone entry file and any declared playback page are present."
        except (OSError, RuntimeError, ValueError, OverflowError, AssertionError):
            # Readers can include private file names and manifest text in exceptions.
            checks.append({
                "name": "simcraft-workbench", "stage": "check", "status": "error",
                "code": "invalid-workbench",
                "message": "Check workbench.json, the build entrypoint and declared local files and assets.",
            })
        else:
            checks.append({"name": "simcraft-workbench", "stage": "check", "status": "ok",
                           "code": "files-checked", "message": message})
    packages = ["simcraft-worlds"]
    if physics:
        packages.extend(["mesa", "mujoco", "numpy", "aiohttp"])
    checks.extend(_package(name) for name in packages)
    checks.append({
        "name": "simcraft-scope", "status": "info", "code": "static-only",
        "untested": ["imports", "model", "service", "controls", "commit"],
        "message": "Imports, model execution, service, controls and registration remain untested. "
                   "Use Desktop prepare, check and trial for runtime evidence." if physics else
                   "Use --simcraft to include physics dependencies. "
                   "Imports, model execution and registration remain untested.",
    })
    return checks
