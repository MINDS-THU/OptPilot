"""Bounded, declarative inputs for a Desktop modeling check. Never import project code here."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata

from .definition_resources import (
    _DIRECTORY_FLAGS, _DESCRIPTOR_MUTATIONS, _capture_file, _invalid_constant,
    _require_kind, _signature, _unique_object, _windows_name,
)
from ._simcraft_assets import verify_live_assets
from .simcraft import _digest, _json

PROFILE = "simcraft-physics-1"
MAX_BYTES = 128 * 1024 * 1024


def _parts(name, *, pattern=False):
    if not isinstance(name, str) or len(name) > 512 or re.search(r'[\x00-\x1f\\:<>|"#%]', name):
        raise ValueError(f"Expected a project-relative path: {name!r}")
    parts = name.split("/")
    if (len(parts) > 24 or any(not part or part.startswith(".") or part.endswith((" ", "."))
                               or (not pattern and re.search(r"[*?\[\]]", part)) for part in parts)):
        raise ValueError(f"Hidden, empty or invalid path: {name!r}")
    if not pattern:
        for part in parts:
            _windows_name(part)
    return parts


def _expand(root, pattern, budget):
    parts = _parts(pattern, pattern=True)
    if parts.count("**") > 1:
        raise ValueError("At most one ** per pattern is supported.")

    def walk(folder, index, depth):
        if depth > 24:
            raise ValueError("Too many nested directories.")
        token = parts[index]
        recursive = token == "**"
        last = index == len(parts) - 1
        if recursive and not last:
            yield from walk(folder, index + 1, depth)
        for item in folder.iterdir():
            budget[0] -= 1
            if budget[0] < 0:
                raise ValueError("Narrow the declared project patterns.")
            if not fnmatchcase(item.name, token):
                continue
            if item.name == "__pycache__":
                continue
            name = item.relative_to(root).as_posix()
            _parts(name)
            info = item.lstat()
            if stat.S_ISDIR(info.st_mode):
                _require_kind(info, "directory", name)
                if recursive or not last:
                    yield from walk(item, index if recursive else index + 1, depth + 1)
            else:
                _require_kind(info, "file", name)
                if last:
                    yield name

    paths = set(walk(root, 0, 0))
    if not paths:
        raise ValueError(f"No matching project files: {pattern}")
    return sorted(paths)


def _read(root, name, remaining, captured):
    # Pin each ancestor while opening its child. A directory swapped for a
    # link after glob expansion must not redirect a read to a different root.
    parts = _parts(name)
    parent = root
    fd = os.open(root, _DIRECTORY_FLAGS) if _DESCRIPTOR_MUTATIONS else None
    try:
        for part in parts[:-1]:
            parent = parent / part
            if fd is not None:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            _require_kind(parent.lstat(), "directory", name)
        path = root / name
        info = path.lstat() if fd is None else os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        _require_kind(info, "file", name)
        if info.st_nlink != 1 or info.st_size > remaining:
            raise ValueError(f"Linked or oversized file: {name}")
        captured[path] = _signature(info)
        return _capture_file(path if fd is None else parts[-1], info, directory_fd=fd)
    except OSError as error:
        raise ValueError(f"Missing or inaccessible project file: {name}") from error
    finally:
        if fd is not None:
            os.close(fd)


def _object(payload):
    result = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object.")
    return result


@dataclass(frozen=True)
class Snapshot:
    identity: str
    title: str
    groups: dict
    live: dict | None
    interaction: dict | None
    digest: str

    def materialize(self, target, *groups):
        for group in groups:
            for name, data in self.groups[group].items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as file:
                    file.write(data)

    def describe(self):
        return {"digest": self.digest, "title": self.title, "id": self.identity,
                "files": {key: {name: len(data) for name, data in group.items()}
                          for key, group in self.groups.items()},
                "live": self.live, "interaction": self.interaction}


def capture(directory, expected=None):
    root = Path(directory).resolve(strict=True)
    captured = {}
    raw = _read(root, "workbench.json", 65536, captured)
    config = _object(raw)
    metadata = config.get("optpilot")
    if not isinstance(metadata, dict) or metadata.get("runtime") != PROFILE:
        raise ValueError(f"Declare optpilot.runtime as {PROFILE}.")
    unknown = set(metadata) - {"id", "runtime", "modelFiles", "live", "tests", "interaction"}
    if unknown:
        raise ValueError(f"Unknown optpilot fields: {sorted(unknown)}")
    identifier = metadata.get("id")
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", identifier):
        raise ValueError("Expected a stable optpilot.id.")
    title = config.get("name", identifier)
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValueError("Expected a short display name.")
    entry = config.get("entrypoint", "model:build")
    if not isinstance(entry, str) or not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*:build", entry):
        raise ValueError("Expected module:build.")
    module = entry.split(":")[0].replace(".", "/")
    canonical = {k: config[k] for k in ("duration", "frame_dt") if k in config}
    for field, value in canonical.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Expected a finite, positive {field}.")
    canonical.update(name=identifier, entrypoint=entry)
    groups = {"model": {"workbench.json": _json(canonical).encode()}, "live": {}, "tests": {}}
    names = {"workbench.json": ("model", "workbench.json")}
    directories = {}
    remaining = MAX_BYTES
    budget = [100000]

    def include(group, name):
        nonlocal remaining
        for parent in Path(name).parents:
            if not parent.parts:
                continue
            spelling = parent.as_posix()
            directory = unicodedata.normalize("NFC", spelling).casefold()
            if directory in names or directories.setdefault(directory, spelling) != spelling:
                raise ValueError(f"Conflicting project directory: {spelling}")
        key = unicodedata.normalize("NFC", name).casefold()
        if key in directories:
            raise ValueError(f"Conflicting project file: {name}")
        if key in names:
            if names[key] != (group, name):
                raise ValueError(f"Conflicting project file: {name}")
            return
        if len(names) >= 2048:
            raise ValueError("Too many declared files.")
        data = _read(root, name, remaining, captured)
        remaining -= len(data)
        names[key] = (group, name)
        groups[group][name] = data

    def expand(group, patterns):
        if not isinstance(patterns, list) or len(patterns) > 100:
            raise ValueError("Use an array of up to 100 file patterns.")
        for pattern in patterns:
            for name in _expand(root, pattern, budget):
                include(group, name)

    for parent in reversed(Path(module).parents):
        if parent.parts:
            _require_kind((root / parent).lstat(), "directory", parent)
            if (root / parent / "__init__.py").exists():
                include("model", (parent / "__init__.py").as_posix())
    entry_file = (root / (module + ".py")).exists()
    if entry_file and (root / module / "__init__.py").exists():
        raise ValueError("Ambiguous SimCraft entrypoint.")
    include("model", module + ".py" if entry_file else module + "/__init__.py")
    expand("model", metadata.get("modelFiles", []))
    live = metadata.get("live")
    if live is not None:
        if not isinstance(live, dict) or set(live) - {"server", "page", "path", "readyPath", "files"}:
            raise ValueError("Invalid live configuration.")
        live = {"path": "/", "readyPath": "/ready", **live}
        for url in (live["path"], live["readyPath"]):
            if (not isinstance(url, str) or not re.fullmatch(r"/(?!/)[^\s\\#]*", url)
                    or len(url) > 1024 or ".." in url.split("/")):
                raise ValueError("Live routes must be same-origin paths.")
        for key, suffix in (("server", ".py"), ("page", ".html")):
            name = live.get(key)
            _parts(name)
            if not name.endswith(suffix):
                raise ValueError(f"Expected live.{key} ending in {suffix}.")
            include("live", name)
        expand("live", live.pop("files", []))
        verify_live_assets(live["page"], {**groups["model"], **groups["live"]})
    interaction = None
    if "interaction" in metadata:
        if not live:
            raise ValueError("An interaction requires live resources.")
        name = metadata["interaction"]
        _parts(name)
        include("tests", name)
        if len(groups["tests"][name]) > 16384:
            raise ValueError("Interaction declaration too large.")
        interaction = _object(groups["tests"][name])
    expand("tests", metadata.get("tests", []))
    if any(_signature(path.lstat()) != saved for path, saved in captured.items()):
        raise ValueError("Project inputs changed during capture. Run check again.")
    hashes = {key: {name: sha256(data).hexdigest() for name, data in group.items()}
              for key, group in groups.items()}
    digest = _digest({"config": sha256(raw).hexdigest(), "files": hashes})
    if expected is not None and digest != expected:
        raise ValueError("Project inputs changed. Run check again.")
    return Snapshot(identifier, title, groups, live, interaction, digest)
