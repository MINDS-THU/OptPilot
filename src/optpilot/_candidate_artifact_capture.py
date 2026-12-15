"""Bounded workspace snapshot for the isolated Generator, using the child UID."""

from contextlib import ExitStack
import base64
import binascii
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


WORKSPACE = "/work"
ARTIFACTS = Path("/artifacts")
MAX_MAPPED_ARTIFACTS = 32
MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 256
MAX_PATH_BYTES = 1024
MAX_DEPTH = 32
MAX_SPOOL_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOTS = 256
OPEN = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _parts(path):
    if (type(path) is not str or len(path.encode("utf-8")) > MAX_PATH_BYTES
            or "\\" in path or any(ord(char) < 32 for char in path)):
        raise ValueError("Invalid workspace path.")
    parts = path.split("/")
    if len(parts) > MAX_DEPTH or any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid workspace path.")
    return parts


def workspace_parts(path):
    if path in (WORKSPACE, "."):
        return []
    if type(path) is str and path.startswith(WORKSPACE + "/"):
        path = path[len(WORKSPACE) + 1:]
    return _parts(path)


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _open_node(parent, name):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISDIR(before.st_mode):
        flags = OPEN | os.O_DIRECTORY
    elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
        flags = OPEN
    else:
        raise ValueError("Workspace node is not an ordinary file or directory.")
    descriptor = os.open(name, flags, dir_fd=parent)
    if _signature(os.fstat(descriptor)) != _signature(before):
        os.close(descriptor)
        raise ValueError("Workspace entry changed during capture.")
    return descriptor


def _check_unchanged(descriptor, before):
    if _signature(os.fstat(descriptor)) != _signature(before):
        raise ValueError("Workspace entry changed during capture.")


def capture_workspace(path, *, workspace=WORKSPACE):
    parts = workspace_parts(path)
    signatures = {}
    entries = []
    remaining = MAX_BYTES

    def read_file(descriptor, before):
        nonlocal remaining
        if before.st_size > remaining:
            raise ValueError("Workspace byte limit exceeded.")
        data = bytearray()
        while len(data) <= before.st_size:
            chunk = os.read(descriptor, min(65536, before.st_size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) != before.st_size:
            raise ValueError("Workspace file changed during capture.")
        remaining -= len(data)
        return base64.b64encode(data).decode("ascii")

    def walk(descriptor, relative, *, verify=False):
        before = os.fstat(descriptor)
        if verify:
            if signatures.pop(relative, None) != _signature(before):
                raise ValueError("Workspace tree changed during capture.")
        else:
            if len(signatures) > MAX_ENTRIES:
                raise ValueError("Workspace entry limit exceeded.")
            signatures[relative] = _signature(before)
        if stat.S_ISREG(before.st_mode):
            if not verify:
                entry = {"kind": "file", "data": read_file(descriptor, before)}
                if relative:
                    entry.update(path=relative, executable=bool(before.st_mode & 0o111))
                    entries.append(entry)
        else:
            if relative and not verify:
                entries.append({"kind": "directory", "path": relative})
            with os.scandir(descriptor) as children:
                for child in children:
                    child_path = relative + "/" + child.name if relative else child.name
                    _parts(child_path)
                    child_fd = _open_node(descriptor, child.name)
                    try:
                        walk(child_fd, child_path, verify=verify)
                    finally:
                        os.close(child_fd)
            entry = {"kind": "directory", "entries": entries}
        _check_unchanged(descriptor, before)
        if not verify:
            return entry

    with ExitStack() as stack:
        descriptor = os.open(workspace, OPEN | os.O_DIRECTORY)
        stack.callback(os.close, descriptor)
        anchors = []
        for name in parts:
            anchors.append((descriptor, os.fstat(descriptor)))
            descriptor = _open_node(descriptor, name)
            stack.callback(os.close, descriptor)
        result = walk(descriptor, "")
        walk(descriptor, "", verify=True)
        if signatures:
            raise ValueError("Workspace tree changed during capture.")
        for anchor, before in reversed(anchors):
            _check_unchanged(anchor, before)
    entries.sort(key=lambda item: item["path"].encode("utf-8"))
    return result


def decode_snapshot(snapshot):
    """Validate the helper output again at the receiving boundary."""
    remaining = MAX_BYTES

    def content(value):
        nonlocal remaining
        if type(value) is not str or len(value) > ((remaining + 2) // 3) * 4:
            raise ValueError("Workspace byte limit exceeded.")
        try:
            payload = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("Invalid workspace file encoding.") from error
        if len(payload) > remaining:
            raise ValueError("Workspace byte limit exceeded.")
        remaining -= len(payload)
        return payload

    if type(snapshot) is not dict:
        raise ValueError("Invalid workspace capture.")
    if snapshot.get("kind") == "file" and set(snapshot) == {"kind", "data"}:
        return content(snapshot["data"])
    if snapshot.get("kind") != "directory" or set(snapshot) != {"kind", "entries"}:
        raise ValueError("Invalid workspace capture.")
    entries = snapshot["entries"]
    if type(entries) is not list or len(entries) > MAX_ENTRIES:
        raise ValueError("Workspace entry limit exceeded.")
    result = []
    for entry in entries:
        if type(entry) is not dict:
            raise ValueError("Invalid workspace entry.")
        _parts(entry.get("path"))
        if entry.get("kind") == "directory" and set(entry) == {"kind", "path"}:
            result.append(entry)
        elif (entry.get("kind") == "file" and set(entry) == {"kind", "path", "executable", "data"}
                and type(entry["executable"]) is bool):
            result.append({**entry, "data": content(entry["data"])})
        else:
            raise ValueError("Invalid workspace entry.")
    return result


def artifact_path(resource):
    if type(resource) is not dict or set(resource) != {"class", "ref"}:
        raise ValueError("Expected a tagged artifact reference.")
    kind, ref = resource["class"], resource["ref"]
    prefix = {"File": "blob:sha256:", "Directory": "directory:sha256:"}.get(kind) if type(kind) is str else None
    if prefix is None or type(ref) is not str or not ref.startswith(prefix) or not re.fullmatch(r"[0-9a-f]{64}", ref[len(prefix):]):
        raise ValueError("Expected a tagged artifact reference.")
    return ARTIFACTS / (kind.lower() + "-" + ref[len(prefix):])


def stage_artifact(resource, snapshot):
    """Publish a complete immutable artifact under the root-owned tmpfs."""
    destination = artifact_path(resource)
    if destination.exists():
        return {"path": str(destination)}
    if sum(1 for _ in ARTIFACTS.iterdir()) >= MAX_MAPPED_ARTIFACTS:
        return {"error": "artifact_limit"}
    captured = decode_snapshot(snapshot)
    if (type(captured) is bytes) != (resource["class"] == "File"):
        raise ValueError("Snapshot kind differs from its artifact reference.")
    try:
        with tempfile.TemporaryDirectory(dir=ARTIFACTS) as temporary:
            target = Path(temporary) / "resource"
            directories = []
            try:
                if type(captured) is bytes:
                    target.write_bytes(captured)
                    target.chmod(0o444)
                else:
                    target.mkdir()
                    directories.append(target)
                    for entry in captured:
                        path = target / entry["path"]
                        if entry["kind"] == "directory":
                            path.mkdir()
                            directories.append(path)
                        else:
                            with path.open("xb") as stream:
                                stream.write(entry["data"])
                            path.chmod(0o555 if entry["executable"] else 0o444)
                    # Moving a directory across parents requires write
                    # permission on the moved directory itself.
                    for path in reversed(directories[1:]):
                        path.chmod(0o555)
                    target.chmod(0o755)
                target.rename(destination)
            finally:
                if target.is_dir():
                    # The guardian owns these directories and needs write
                    # permission for TemporaryDirectory to remove them.
                    for path in directories:
                        path.chmod(0o700)
    except OSError as error:
        if error.errno != errno.ENOSPC:
            raise
        return {"error": "artifact_limit"}
    return {"path": str(destination)}


def main():
    try:
        snapshot = capture_workspace(sys.argv[1])
    except (OSError, ValueError):
        return 3
    sys.stdout.buffer.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
