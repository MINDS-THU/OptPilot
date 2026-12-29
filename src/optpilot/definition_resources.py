"""Immutable author-side file and directory resources in the experiment blob store.

Directory identity includes the exact UTF-8 paths, empty directories and file
execute flags. Materializations are new private copies, never links to sources
or mutable storage files. Runtime authorization is outside this author API.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Iterator

from ._content_identity import BlobRef, canonical_json_bytes
from ._experiment_store import database, transaction


DIRECTORY_FORMAT = "optpilot.directory.v1"
_DIRECTORY_PREFIX = "directory:sha256:"
_DIRECTORY_REF = re.compile(r"directory:sha256:[0-9a-f]{64}\Z")
_MAX_CACHED_MANIFEST_BYTES = 128 * 1024
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = _READ_FLAGS | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_DIRECTORY_FLAGS = _READ_FLAGS | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
_DESCRIPTOR_MUTATIONS = bool(
    getattr(os, "O_NOFOLLOW", 0)
    and getattr(os, "O_DIRECTORY", 0)
    and all(function in os.supports_dir_fd for function in (os.open, os.mkdir, os.stat, os.unlink, os.rmdir))
)


def freeze_file(store: str | Path, path: str | Path) -> dict[str, str]:
    """Freeze one ordinary file; reject symlinks and changes during capture."""
    source = _absolute(path)
    before = source.lstat()
    _require_kind(before, "file", str(source))
    data = _capture_file(source, before)
    with database(store) as db, transaction(db):
        return store_file(db, data)


def freeze_directory(store: str | Path, path: str | Path) -> dict[str, str]:
    """Freeze a complete tree, including explicit empty directories."""
    manifest, content = capture_directory(path)
    with database(store) as db, transaction(db):
        return store_directory(db, manifest, content)


def capture_directory(path: str | Path) -> tuple[dict, dict[str, bytes]]:
    """Collect a verified snapshot without creating a ledger or reserving a revision."""
    source = _absolute(path)
    entries: list[dict[str, Any]] = []
    content: dict[str, bytes] = {}
    captured: dict[str, tuple] = {}
    _walk_source(source, entries, content, captured)
    # Revisit early files after later files have been captured. This catches
    # mutations that happened after an individual file's post-read check.
    verified: dict[str, tuple] = {}
    _walk_source(source, None, None, verified)
    if captured != verified:
        raise ValueError("Source directory changed during capture.")
    entries.sort(key=lambda entry: entry["path"].encode("utf-8"))
    manifest = {"format": DIRECTORY_FORMAT, "entries": entries}
    return manifest, content


def read_file(store: str | Path, resource: dict[str, str]) -> bytes:
    """Read a FileRef after checking its stored bytes and content identity."""
    _resource_ref(resource, expected="File")
    with _snapshot(store) as db:
        return verify_resource(db, resource)


def read_directory(store: str | Path, resource: dict[str, str]) -> dict:
    """Read a canonical DirectoryRef manifest and verify every file blob."""
    _resource_ref(resource, expected="Directory")
    with _snapshot(store) as db:
        return verify_resource(db, resource)


def materialize_resource(
    store: str | Path,
    resource: dict[str, str],
    destination: str | Path,
    *,
    writable: bool = False,
) -> Path:
    """Create a new destination file/tree, read-only unless writable is true.

    The destination's parent must exist. Existing destinations are never
    replaced, including symlinks. A failed write removes only entries created
    by this invocation and still carrying their original filesystem identity.
    Standalone FileRef has no execute metadata; only directory file entries do.
    POSIX mutations use pinned directory descriptors. Platforms without these
    APIs (including Windows) check ancestors and reparse points before each
    mutation, but do not guarantee containment against simultaneous same-user
    parent replacement; callers must keep the new destination private.
    """
    if not isinstance(writable, bool):
        raise TypeError("writable must be a boolean.")
    with _snapshot(store) as db:
        value = verify_resource(db, resource)
        if resource["class"] == "File":
            manifest = None
            content = {resource["ref"]: value}
        else:
            manifest = value
            content = {
                entry["blob"]: _read_blob(db, entry["blob"])
                for entry in manifest["entries"] if entry["kind"] == "file"
            }
    target = _absolute(destination)
    # The parent is an author-selected location, not part of the resource.
    parent = target.parent.resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("Materialization destination parent must be a directory.")
    target = parent / target.name
    if os.name == "nt":
        _windows_name(target.name)
        if manifest is not None:
            for entry in manifest["entries"]:
                for component in _safe_parts(entry["path"]):
                    _windows_name(component)
    owned = _OwnedEntries(parent)
    try:
        if manifest is None:
            _write_new_file(target, content[resource["ref"]], False, writable, owned)
        else:
            _make_directory(target, owned)
            for entry in manifest["entries"]:
                path = target.joinpath(*_safe_parts(entry["path"]))
                if entry["kind"] == "directory":
                    _make_directory(path, owned)
                else:
                    _write_new_file(path, content[entry["blob"]], entry["executable"], writable, owned)
            for path, identity, directory in reversed(owned):
                if directory:
                    _verify_owned_ancestors(path, owned)
                    _chmod_owned(path, identity, 0o755 if writable else 0o555, owned=owned)
        return target
    except BaseException:
        _clean_owned(owned)
        raise
    finally:
        owned.close()


def verify_resource(db, resource: dict[str, str]) -> bytes | dict:
    """Verify a reference inside the caller's existing database transaction.

    Return file bytes or the directory manifest. This performs no write and
    requires no separate resource database or definition-version record.
    """
    kind, ref = _resource_ref(resource)
    payload = _read_blob(db, ref)
    if kind == "File":
        return payload
    if len(payload) <= _MAX_CACHED_MANIFEST_BYTES:
        _check_manifest_bytes(payload, ref)
        # Give each caller a fresh tree. A valid manifest says nothing about the
        # presence or integrity of its files in the current database snapshot.
        manifest = json.loads(payload)
    else:
        manifest = _decode_manifest(payload, ref)
    for entry in manifest["entries"]:
        if entry["kind"] == "file":
            _read_blob(db, entry["blob"])
    return manifest


@lru_cache(maxsize=16)
def _check_manifest_bytes(payload: bytes, ref: str) -> None:
    _decode_manifest(payload, ref)


def _decode_manifest(payload: bytes, ref: str) -> dict:
    try:
        manifest = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid directory manifest {ref!r}: {error}") from error
    validate_directory_manifest(manifest)
    if canonical_json_bytes(manifest) != payload:
        raise ValueError(f"Directory manifest is not canonical JSON: {ref!r}.")
    return manifest


def store_file(db, data: bytes) -> dict[str, str]:
    """Store file bytes in a caller-owned transaction; never mask collisions."""
    ref = str(BlobRef.from_bytes(data))
    _put_blob(db, ref, data)
    return {"class": "File", "ref": ref}


def store_directory(db, manifest: dict, content: dict[str, bytes] | None = None) -> dict[str, str]:
    """Store an already canonical-shaped manifest and its verified file blobs."""
    validate_directory_manifest(manifest)
    for ref, payload in (content or {}).items():
        BlobRef.parse(ref)
        _put_blob(db, ref, payload)
    for entry in manifest["entries"]:
        if entry["kind"] == "file":
            _read_blob(db, entry["blob"])
    payload = canonical_json_bytes(manifest)
    ref = directory_ref(payload)
    _put_blob(db, ref, payload)
    return {"class": "Directory", "ref": ref}


def directory_ref(canonical_manifest: bytes) -> str:
    """Return the declared directory hash domain, without re-encoding bytes."""
    return _DIRECTORY_PREFIX + hashlib.sha256(b"optpilot/directory/v1\0" + canonical_manifest).hexdigest()


def validate_directory_manifest(manifest: Any) -> None:
    """Check schema, safe paths, exact ordering, uniqueness and explicit parents."""
    errors = list(_manifest_validator().iter_errors(manifest))
    if errors:
        error = errors[0]
        location = "/" + "/".join(str(part) for part in error.absolute_path)
        raise ValueError(f"Invalid directory manifest at {location}: {error.message}")
    kinds = {}
    paths = []
    for entry in manifest["entries"]:
        path = entry["path"]
        _safe_parts(path)
        if path in kinds:
            raise ValueError(f"Duplicate directory manifest path: {path!r}.")
        paths.append(path)
        kinds[path] = entry["kind"]
    if paths != sorted(paths, key=lambda path: path.encode("utf-8")):
        raise ValueError("Directory manifest entries must be sorted by path UTF-8 bytes.")
    for path in paths:
        parts = _safe_parts(path)
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if kinds.get(parent) != "directory":
                raise ValueError(f"Missing directory parent or file/directory conflict: {parent!r}.")


def _put_blob(db, ref: str, data: bytes) -> None:
    if not isinstance(data, bytes):
        raise TypeError("Resource content must be bytes.")
    _verify_bytes(ref, data)
    current = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()
    if current is not None:
        if current[0] != data:
            raise ValueError(f"Stored resource has different bytes for identity {ref!r}.")
        return
    db.execute("INSERT INTO blobs(id,bytes) VALUES (?,?)", (ref, data))


def _read_blob(db, ref: str) -> bytes:
    row = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown frozen resource: {ref!r}.")
    payload = row[0]
    if not isinstance(payload, bytes):
        raise ValueError(f"Stored resource is not bytes: {ref!r}.")
    _verify_bytes(ref, payload)
    return payload


def _verify_bytes(ref: str, payload: bytes) -> None:
    if ref.startswith(_DIRECTORY_PREFIX):
        if not _DIRECTORY_REF.fullmatch(ref) or directory_ref(payload) != ref:
            raise ValueError(f"Directory resource digest mismatch: {ref!r}.")
    else:
        BlobRef.parse(ref)
        if str(BlobRef.from_bytes(payload)) != ref:
            raise ValueError(f"File resource digest mismatch: {ref!r}.")


def _resource_ref(resource: Any, *, expected: str | None = None) -> tuple[str, str]:
    if not isinstance(resource, dict) or set(resource) != {"class", "ref"}:
        raise ValueError("A resource reference must contain exactly class and ref.")
    kind, ref = resource["class"], resource["ref"]
    if kind not in ("File", "Directory") or (expected is not None and kind != expected):
        raise ValueError(f"Expected a {expected or 'File or Directory'} resource reference.")
    if not isinstance(ref, str):
        raise ValueError("Resource ref must be a string.")
    if kind == "File":
        BlobRef.parse(ref)
    elif not _DIRECTORY_REF.fullmatch(ref):
        raise ValueError("Invalid directory resource reference.")
    return kind, ref


@lru_cache(maxsize=1)
def _manifest_validator():
    from jsonschema import Draft202012Validator

    path = resources.files("optpilot.schemas").joinpath("directory-manifest-v1.schema.json")
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def _safe_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if "\\" in path or "\0" in path or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Expected a safe relative POSIX resource path: {path!r}.")
    try:
        path.encode("utf-8")
    except UnicodeError as error:
        raise ValueError("Resource paths must be valid UTF-8 strings.") from error
    return parts


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON property: {key!r}.")
        value[key] = item
    return value


def _invalid_constant(value):
    raise ValueError(f"Not a JSON number: {value}.")


@contextmanager
def _snapshot(store) -> Iterator[Any]:
    with database(store) as db:
        db.execute("BEGIN")
        try:
            yield db
        finally:
            db.rollback()


def _absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(os.fspath(Path(path).expanduser())))


def _signature(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_open_file(path_info: os.stat_result, descriptor_info: os.stat_result) -> bool:
    path_signature, descriptor_signature = _signature(path_info), _signature(descriptor_info)
    # Python 3.12 on Windows can mix creation and metadata change times in
    # st_ctime depending on the accessor. Compare explicit creation times
    # across accessors and keep st_ctime for comparisons within one accessor.
    if os.name == "nt":
        path_birth = getattr(path_info, "st_birthtime_ns", None)
        descriptor_birth = getattr(descriptor_info, "st_birthtime_ns", None)
        if path_birth is not None or descriptor_birth is not None:
            return path_birth == descriptor_birth and path_signature[:-1] == descriptor_signature[:-1]
    return path_signature == descriptor_signature


def _require_kind(info: os.stat_result, kind: str, label: str) -> None:
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    expected = stat.S_ISREG if kind == "file" else stat.S_ISDIR
    if reparse or not expected(info.st_mode):
        raise ValueError(f"Resource {label!r} must be an ordinary {kind}; symlinks and special files are unsupported.")


def _read_file_descriptor(descriptor: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(descriptor, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _capture_file(path, before, *, directory_fd=None) -> bytes:
    _require_kind(before, "file", str(path))
    try:
        descriptor = os.open(path, _FILE_FLAGS, dir_fd=directory_fd)
    except OSError as error:
        raise ValueError(f"Resource file could not be opened without following symlinks: {path!s}.") from error
    try:
        opened = os.fstat(descriptor)
        _require_kind(opened, "file", str(path))
        if not _same_open_file(before, opened):
            raise ValueError("Source file changed before capture.")
        payload = _read_file_descriptor(descriptor)
        after = os.fstat(descriptor)
        current = os.stat(path, dir_fd=directory_fd, follow_symlinks=False)
        _require_kind(current, "file", str(path))
        if _signature(opened) != _signature(after) or _signature(before) != _signature(current):
            raise ValueError("Source file changed during capture.")
        if len(payload) != opened.st_size:
            raise ValueError("Source file size changed during capture.")
        return payload
    finally:
        os.close(descriptor)


def _walk_source(source: Path, entries, content, signatures) -> None:
    before = source.lstat()
    _require_kind(before, "directory", str(source))
    # Descriptor-rooted traversal prevents replacing a captured directory with
    # a symlink to an unrelated tree. The fallback retains identity checks on
    # platforms whose Python does not provide descriptor-relative traversal.
    if os.open in os.supports_dir_fd and os.listdir in os.supports_fd:
        descriptor = os.open(source, _DIRECTORY_FLAGS)
        try:
            if _signature(os.fstat(descriptor)) != _signature(before):
                raise ValueError("Source directory changed before capture.")
            _walk_directory(descriptor, "", entries, content, signatures, relative=True)
            if _signature(source.lstat()) != _signature(before):
                raise ValueError("Source directory changed during capture.")
        finally:
            os.close(descriptor)
    else:
        _walk_directory(source, "", entries, content, signatures, relative=False)
        if _signature(source.lstat()) != _signature(before):
            raise ValueError("Source directory changed during capture.")


def _walk_directory(directory, prefix, entries, content, signatures, *, relative):
    before = os.fstat(directory) if relative else directory.lstat()
    _require_kind(before, "directory", prefix or ".")
    signatures[prefix] = _signature(before)
    names = os.listdir(directory)
    for name in sorted(names, key=lambda item: item.encode("utf-8")):
        path = f"{prefix}/{name}" if prefix else name
        _safe_parts(path)
        info = os.stat(name, dir_fd=directory, follow_symlinks=False) if relative else (directory / name).lstat()
        if stat.S_ISDIR(info.st_mode):
            _require_kind(info, "directory", path)
            if entries is not None:
                entries.append({"path": path, "kind": "directory"})
            if relative:
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory)
                try:
                    if _signature(os.fstat(child)) != _signature(info):
                        raise ValueError("Source directory changed before capture.")
                    _walk_directory(child, path, entries, content, signatures, relative=True)
                    if _signature(os.stat(name, dir_fd=directory, follow_symlinks=False)) != _signature(info):
                        raise ValueError("Source directory changed during capture.")
                finally:
                    os.close(child)
            else:
                _walk_directory(directory / name, path, entries, content, signatures, relative=False)
        else:
            _require_kind(info, "file", path)
            signatures[path] = _signature(info)
            if entries is not None:
                data = _capture_file(name if relative else directory / name, info, directory_fd=directory if relative else None)
                ref = str(BlobRef.from_bytes(data))
                if ref in content and content[ref] != data:
                    raise ValueError("Captured file content identity collision.")
                content[ref] = data
                entries.append({"path": path, "kind": "file", "blob": ref, "executable": bool(info.st_mode & 0o111)})
    after = os.fstat(directory) if relative else directory.lstat()
    if _signature(before) != _signature(after) or set(names) != set(os.listdir(directory)):
        raise ValueError("Source directory changed during capture.")


def _windows_name(name: str) -> None:
    base = name.split(".", 1)[0].upper()
    reserved = {"CON", "PRN", "AUX", "NUL", "CLOCK$"}
    reserved.update(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³")
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((" ", ".")) or base in reserved:
        raise ValueError(f"Resource name cannot be materialized on Windows: {name!r}.")


def _identity(info) -> tuple[int, int]:
    return info.st_dev, info.st_ino


class _OwnedEntries(list):
    def __init__(self, parent: Path):
        super().__init__()
        self.directories = {}
        self.parent = parent
        self.parent_fd = None
        if _DESCRIPTOR_MUTATIONS:
            before = parent.lstat()
            _require_kind(before, "directory", str(parent))
            descriptor = os.open(parent, _DIRECTORY_FLAGS)
            if _identity(os.fstat(descriptor)) != _identity(before):
                os.close(descriptor)
                raise ValueError("Materialization destination parent changed before creation.")
            self.parent_fd = descriptor

    def close(self):
        if self.parent_fd is not None:
            os.close(self.parent_fd)
            self.parent_fd = None

    def append(self, entry):
        super().append(entry)
        path, identity, directory = entry
        if directory:
            self.directories[path] = identity


def _make_directory(path: Path, owned) -> None:
    with _mutation_parent(path, owned) as parent_fd:
        try:
            if parent_fd is None:
                path.mkdir(mode=0o700)
            else:
                os.mkdir(path.name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError as error:
            raise FileExistsError(f"Destination exists or aliases another resource name: {path!s}.") from error
        info = _stat_at(path, parent_fd)
        _require_kind(info, "directory", str(path))
        identity = _identity(info)
        owned.append((path, identity, True))
        try:
            _verify_owned_ancestors(path, owned)
        except BaseException:
            _remove_at(path, identity, True, parent_fd)
            raise


def _write_new_file(path: Path, data: bytes, executable: bool, writable: bool, owned) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with _mutation_parent(path, owned) as parent_fd:
        descriptor = os.open(path if parent_fd is None else path.name, flags, 0o600, dir_fd=parent_fd)
        identity = _identity(os.fstat(descriptor))
        owned.append((path, identity, False))
        try:
            _verify_owned_ancestors(path, owned)
            _require_owned(path, identity, parent_fd)
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("Could not finish writing frozen resource.")
                view = view[written:]
            mode = (0o755 if executable else 0o644) if writable else (0o555 if executable else 0o444)
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, mode)
            else:
                _chmod_owned(path, identity, mode, owned=owned)
            _verify_owned_ancestors(path, owned)
            _require_owned(path, identity, parent_fd)
        except BaseException:
            os.close(descriptor)
            descriptor = None
            # Use the already pinned parent even if its visible pathname has
            # just been replaced. No outside pathname is traversed or removed.
            _remove_at(path, identity, False, parent_fd)
            raise
        finally:
            if descriptor is not None:
                os.close(descriptor)


def _chmod_owned(path: Path, identity, mode: int, *, owned=None) -> None:
    with _mutation_parent(path, owned) as parent_fd:
        info = _require_owned(path, identity, parent_fd)
        if hasattr(os, "fchmod") and getattr(os, "O_NOFOLLOW", 0):
            flags = _DIRECTORY_FLAGS if stat.S_ISDIR(info.st_mode) else _FILE_FLAGS
            descriptor = os.open(path if parent_fd is None else path.name, flags, dir_fd=parent_fd)
            try:
                if _identity(os.fstat(descriptor)) != identity:
                    raise ValueError("Materialization destination changed while setting permissions.")
                os.fchmod(descriptor, mode)
            finally:
                os.close(descriptor)
        else:
            # Windows Python 3.10 lacks follow_symlinks=False for chmod.
            os.chmod(path, mode)


def _stat_at(path: Path, parent_fd):
    return path.lstat() if parent_fd is None else os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)


def _require_owned(path: Path, identity, parent_fd=None):
    info = _stat_at(path, parent_fd)
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if _identity(info) != identity or stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError("Materialization destination changed while writing.")
    return info


def _verify_owned_ancestors(path: Path, owned) -> None:
    if owned.parent_fd is not None:
        with _mutation_parent(path, owned):
            return
    directories = owned.directories
    # Check from the newly created root downwards, before resolving any child
    # through it. Caller-selected ancestors above that root are outside this
    # copy's ownership. New directories stay 0700 until all writes finish.
    for ancestor in reversed(path.parents):
        if ancestor in directories:
            info = _require_owned(ancestor, directories[ancestor])
            _require_kind(info, "directory", str(ancestor))


@contextmanager
def _mutation_parent(path: Path, owned):
    if owned is None or owned.parent_fd is None:
        if owned is not None:
            _verify_owned_ancestors(path, owned)
        yield None
        return
    descriptor = os.dup(owned.parent_fd)
    try:
        _require_owned(owned.parent, _identity(os.fstat(descriptor)))
        current = owned.parent
        for component in path.parent.relative_to(owned.parent).parts:
            current = current / component
            identity = owned.directories.get(current)
            if identity is None:
                raise ValueError("Materialization parent is not an owned directory.")
            _require_kind(_require_owned(current, identity, descriptor), "directory", str(current))
            try:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=descriptor)
            except OSError as error:
                raise ValueError("Materialization destination parent changed while opening.") from error
            info = os.fstat(child)
            if _identity(info) != identity or not stat.S_ISDIR(info.st_mode):
                os.close(child)
                raise ValueError("Materialization destination parent changed while opening.")
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _remove_at(path: Path, identity, directory: bool, parent_fd) -> None:
    try:
        _require_owned(path, identity, parent_fd)
        if parent_fd is not None:
            operation = os.rmdir if directory else os.unlink
            operation(path.name, dir_fd=parent_fd)
        elif directory:
            path.rmdir()
        else:
            if os.name == "nt":
                os.chmod(path, stat.S_IWRITE)
            path.unlink()
    except (OSError, ValueError):
        pass


def _clean_owned(owned) -> None:
    # All entries start writable; on read-only finalization failure restore
    # directory write permissions before removing children. Never touch a
    # replaced destination or files created by another invocation.
    for path, identity, directory in owned:
        try:
            _verify_owned_ancestors(path, owned)
            if directory:
                _chmod_owned(path, identity, 0o700, owned=owned)
        except (OSError, ValueError):
            pass
    for path, identity, directory in reversed(owned):
        try:
            with _mutation_parent(path, owned) as parent_fd:
                _remove_at(path, identity, directory, parent_fd)
        except (OSError, ValueError):
            pass
