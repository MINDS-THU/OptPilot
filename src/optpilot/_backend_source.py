"""Freeze the actual backend package without copying it to a temporary tree."""

import stat
from pathlib import Path

from ._content_identity import BlobRef
from ._experiment_store import database, transaction
from .definition_resources import (
    DIRECTORY_FORMAT, _capture_file, _signature, store_directory,
)


def _source_files(root, include_file_symlinks):
    selected = {}
    root_depth = len(root.parts)
    for path in root.rglob("*"):
        if path.suffix not in (".py", ".json", ".sql") or "__pycache__" in path.parts:
            continue
        try:
            original = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        # The execution backend historically copied file-link targets; the
        # Candidate backend omitted them. Neither traversed directory links.
        if stat.S_ISLNK(original.st_mode):
            if not include_file_symlinks or not path.is_file():
                continue
            target = path.resolve(strict=True)
            info = target.lstat()
        elif stat.S_ISREG(original.st_mode):
            target, info = path, original
        else:
            continue
        # rglob yields descendants with the unchanged root prefix.
        relative = "/".join(path.parts[root_depth:])
        selected[relative] = (target, _signature(original), info)
    return selected


def _identities(selected):
    return {name: (str(path), original, _signature(info))
            for name, (path, original, info) in selected.items()}


def backend_source_snapshot(root, *, include_file_symlinks):
    """Read current Python/JSON/SQL bytes and normalized manifest without IO effects.

    Every call reads the selected files and rechecks the source tree.
    Neither filesystem metadata nor a previous store is a content cache.
    Only parents of selected files are included, as in the old copy operation.
    """
    root = Path(root)
    selected = _source_files(root, include_file_symlinks)
    entries, content, directories = [], {}, set()
    for name, (path, _, before) in selected.items():
        data = _capture_file(path, before)
        blob = str(BlobRef.from_bytes(data))
        content[blob] = data
        relative = "optpilot/" + name
        parent = relative.rpartition("/")[0]
        while parent and parent not in directories:
            directories.add(parent)
            parent = parent.rpartition("/")[0]
        entries.append({"path": relative, "kind": "file", "blob": blob, "executable": False})
    if _identities(selected) != _identities(_source_files(root, include_file_symlinks)):
        raise ValueError("Backend source changed during capture.")
    entries.extend({"path": name, "kind": "directory"} for name in directories)
    entries.sort(key=lambda entry: entry["path"].encode("utf-8"))
    return {"format": DIRECTORY_FORMAT, "entries": entries}, content


def freeze_backend_source(store, root, *, include_file_symlinks):
    """Capture actual source and validate/store its content in one transaction."""
    manifest, content = backend_source_snapshot(root, include_file_symlinks=include_file_symlinks)
    with database(store) as db, transaction(db):
        return store_directory(db, manifest, content)
