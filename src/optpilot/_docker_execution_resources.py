"""Bounded verified resource reads and provider-private immutable staging."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from .definition_resources import _verify_bytes, validate_directory_manifest
from .sdk.protocol import DEFAULT_MAX_LINE_BYTES, decode_json, encode_json
from ._docker_execution_contract import MAX_JSON, MAX_RESOURCE_BYTES, MAX_RESOURCE_ENTRIES, MAX_SCORE_STDIN_BYTES


def capture(store, references, *, max_bytes=MAX_RESOURCE_BYTES, max_entries=MAX_RESOURCE_ENTRIES):
    """Read only granted blobs, cap in SQL before selecting any BLOB bytes."""
    path = Path(store).absolute() / "experiments.sqlite3"
    content, manifests = {}, {}
    remaining = MAX_RESOURCE_BYTES
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")

        def read(ref, maximum):
            nonlocal remaining
            if ref in content:
                return content[ref]
            maximum = min(maximum, remaining)
            row = db.execute("SELECT length(bytes), CASE WHEN length(bytes)<=? THEN bytes END "
                             "FROM blobs WHERE id=?", (maximum, ref)).fetchone()
            if row is None or type(row[0]) is not int or row[0] > maximum or type(row[1]) is not bytes:
                raise ValueError("Granted resource is missing or exceeds the bounded capture budget.")
            _verify_bytes(ref, row[1])
            content[ref] = row[1]
            remaining -= len(row[1])
            return row[1]

        entries = 0
        for resource in references:
            raw = read(resource["ref"], MAX_JSON if resource["class"] == "Directory" else remaining)
            if resource["class"] == "Directory":
                manifest = decode_json(raw, max_bytes=MAX_JSON)
                if encode_json(manifest, max_bytes=MAX_JSON) != raw:
                    raise ValueError("Resource manifest is not canonical.")
                validate_directory_manifest(manifest)
                entries += len(manifest["entries"])
                if entries > max_entries:
                    raise ValueError("Granted resources contain too many entries.")
                manifests[resource["ref"]] = manifest
                for entry in manifest["entries"]:
                    if entry["kind"] == "file":
                        read(entry["blob"], remaining)
    return content, manifests


def _write(path, data, mode):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        os.fchmod(stream.fileno(), mode)


def snapshot(directory):
    """Check the exact ordinary file tree and modes against saved capture evidence."""
    result = []
    total = 0
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Private staged resource became a symlink.")
        relative = path.relative_to(directory).as_posix()
        if path.is_dir():
            result.append([relative, "directory"])
        elif path.is_file():
            total += path.stat().st_size
            if total > MAX_RESOURCE_BYTES + 2 * MAX_JSON:
                raise ValueError("Private staged resource exceeds its capture bound.")
            result.append([relative, "file", hashlib.sha256(path.read_bytes()).hexdigest(),
                           bool(path.stat().st_mode & 0o111)])
        else:
            raise ValueError("Private staged resources must be ordinary files.")
        if len(result) > MAX_RESOURCE_ENTRIES + 512:
            raise ValueError("Private staged resource contains too many entries.")
    return result


def staged_request_bytes(request):
    """Encode the exact bounded guardian request, including escaped UTF-8 stdin."""
    source = request["input"]
    stdin_limit = MAX_SCORE_STDIN_BYTES if request.get("stdin_profile") == "score" else DEFAULT_MAX_LINE_BYTES
    native = {"command": source["command"],
              "stdin": encode_json(source["stdin"], max_bytes=stdin_limit).decode("utf-8") + "\n",
              "resources": {resource["ref"]: "/optpilot/resources/" + str(index)
                            for index, resource in enumerate(source["resources"])},
              "timeout_seconds": request["timeout_seconds"], "max_output_bytes": request["max_output_bytes"]}
    if "hard_deadline" in request:
        native.update(hard_deadline=request["hard_deadline"], hard_clock=request["hard_clock"])
        if "host_guard" in request:
            native["host_guard"] = request["host_guard"]
    if "procedure_channel" in request:
        if (request["procedure_channel"] != "isolated-stdio.v1" or native.get("host_guard") != "pid1-usr1.v1"
                or source["resources"] or "stdin_profile" in request or source["stdin"]["start"]["role"] != "procedure"):
            raise ValueError("The isolated Procedure must use the guarded native profile.")
        native["procedure_channel"] = request["procedure_channel"]
        native["stdin"] = encode_json(source["stdin"]["start"], max_bytes=DEFAULT_MAX_LINE_BYTES - 1).decode() + "\n"
    return encode_json(native, max_bytes=MAX_JSON)


def stage(directory, request, store, worker, *, watchdog=None, procedure_worker=None):
    """Create one durable private copy. No source path or Core database is mounted."""
    native = staged_request_bytes(request)
    source = request["input"]
    content, manifests = capture(store, [source["source"], *source["resources"]])
    temporary = Path(tempfile.mkdtemp(prefix=".capture-", dir=directory.parent))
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

        materialize(source["source"], temporary / "source")
        grants = temporary / "resources"
        grants.mkdir(mode=0o755)
        for index, resource in enumerate(source["resources"]):
            materialize(resource, grants / str(index))
        runtime = temporary / "runtime"
        runtime.mkdir(mode=0o755)
        _write(runtime / "worker.py", worker, 0o444)
        if watchdog is None:
            watchdog = Path(__file__).with_name("_docker_execution_watchdog.py").read_bytes()
        _write(runtime / "_docker_execution_watchdog.py", watchdog, 0o444)
        if "procedure_channel" in request:
            name = "_docker_execution_procedure.py"
            if procedure_worker is None:
                raise ValueError("Missing pinned Procedure channel helper.")
            _write(runtime / name, procedure_worker, 0o444)
        _write(runtime / "request.json", native, 0o444)
        grants.chmod(0o555)
        runtime.chmod(0o555)
        tree = snapshot(temporary)
        if directory.exists():
            # A crash can occur after publication and before the journal commit.
            # Reuse only an exact verified copy of the original immutable input.
            if snapshot(directory) != tree:
                raise ValueError("Existing staged input differs from the fixed request.")
            return tree
        # Persist every directory before publishing the immutable staging name.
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
