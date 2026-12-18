"""Explicit immutable Candidate/source/SDK grants; no host Core store mount."""

import os
from pathlib import Path
import shutil
import tempfile

from ._docker_execution_resources import _write, capture, snapshot
from .definition_resources import freeze_directory
from .sdk.candidate_protocol import encode_json


def freeze_candidate_sdk(store):
    """Freeze the actual two-file stdlib SDK as an explicit runtime dependency."""
    return _freeze_program_sdk(store, ("candidate.py", "candidate_protocol.py"))


def freeze_generator_sdk(store):
    """Freeze the bounded raw Generator wire validator for isolated code."""
    return _freeze_program_sdk(store, ("candidate_protocol.py",))


def _freeze_program_sdk(store, names):
    sdk = Path(__file__).parent / "sdk"
    with tempfile.TemporaryDirectory(prefix="optpilot-candidate-sdk-") as temporary:
        root = Path(temporary)
        for name in names:
            (root / name).write_bytes((sdk / name).read_bytes())
        return freeze_directory(store, root)


def stage_candidate(directory, request, store, runtime_files):
    source = request["input"]
    content, manifests = capture(store, [source["program"]["source"], source["sdk"], *source["resources"]])
    temporary = Path(tempfile.mkdtemp(prefix=".candidate-capture-", dir=directory.parent))
    try:
        def materialize(resource, target):
            if resource["class"] == "File":
                _write(target, content[resource["ref"]], 0o444)
                return
            target.mkdir(mode=0o755)
            for entry in manifests[resource["ref"]]["entries"]:
                path = target / entry["path"]
                if entry["kind"] == "directory":
                    path.mkdir(mode=0o755)
                else:
                    _write(path, content[entry["blob"]], 0o555 if entry["executable"] else 0o444)
            for path in reversed(list(target.rglob("*"))):
                if path.is_dir():
                    path.chmod(0o555)
            target.chmod(0o555)

        materialize(source["program"]["source"], temporary / "source")
        materialize(source["sdk"], temporary / "sdk")
        grants = temporary / "resources"
        grants.mkdir(mode=0o755)
        mapping = {}
        for index, resource in enumerate(source["resources"]):
            materialize(resource, grants / str(index))
            mapping[resource["ref"]] = "/optpilot/resources/" + str(index)
        runtime = temporary / "runtime"
        runtime.mkdir(mode=0o755)
        for name, data in runtime_files.items():
            _write(runtime / name, data, 0o444)
        native = {"command": source["program"]["command"], "start": source["start"], "resources": mapping,
                  "sdk_path": "/optpilot/sdk", **request["caps"]}
        _write(runtime / "request.json", encode_json(native, max_bytes=4 * 1024 * 1024), 0o444)
        grants.chmod(0o555)
        runtime.chmod(0o555)
        tree = snapshot(temporary)
        if directory.exists():
            if snapshot(directory) != tree:
                raise ValueError("Existing Candidate capture differs from immutable input.")
            return tree
        for path in [*temporary.rglob("*"), temporary]:
            if path.is_dir():
                descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        temporary.rename(directory)
        descriptor = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return tree
    finally:
        if temporary.exists():
            for path in temporary.rglob("*"):
                if path.is_dir():
                    path.chmod(0o755)
            shutil.rmtree(temporary)
