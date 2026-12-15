"""Restore verified Evaluation bundles into a separate archive directory."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import tempfile

from . import evaluation_report_bundle, evaluation_runtime_bundle
from ._content_identity import canonical_json_bytes, request_digest
from .evaluation_report_bundle import _canonical


FORMAT = "optpilot.evaluation-archive.v1"
SHARDED_FORMAT = "optpilot.evaluation-archive.v2"
_REPORT_NAME = "report.zip"
_RUNTIME_NAME = {FORMAT: "runtime.zip", SHARDED_FORMAT: "runtime-shards"}
_SUMMARY_NAME = "manifest.json"
_SUMMARY_LIMIT = 128 * 1024
_RUN_FIELDS = ("evaluation_version", "evaluation_run_id", "allocated_at", "admitted_at",
               "activity_ended_at", "sealed_at")
_COPY_CHUNK = 128 * 1024


def _open_at(path, flags):
    # Avoid waiting for a FIFO or following a symlink substituted after lstat.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


@contextmanager
def _regular_file(path, limit):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("An Evaluation archive member must be a regular file.")
    if before.st_size > limit:
        raise ValueError("An Evaluation archive member exceeds its file size limit.")
    with open(path, "rb", opener=_open_at) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("An Evaluation archive member changed before it could be read.")
        if opened.st_size > limit:
            raise ValueError("An Evaluation archive member exceeds its file size limit.")
        yield stream
        final = os.fstat(stream.fileno())
        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            raise ValueError("An Evaluation archive member changed while being read.")


def _copy(source, target, limit):
    digest, size = hashlib.sha256(), 0
    with _regular_file(source, limit) as original:
        target.touch(mode=0o600, exist_ok=False)
        with target.open("wb") as staged:
            while block := original.read(min(_COPY_CHUNK, limit - size + 1)):
                size += len(block)
                if size > limit:
                    raise ValueError("An Evaluation archive member exceeds its file size limit.")
                digest.update(block)
                staged.write(block)
    return {"size": size, "sha256": digest.hexdigest()}


def _paired(report, runtime, members, archive_format):
    report_metadata, runtime_metadata = report["metadata"], runtime["metadata"]
    run = {key: report_metadata[key] for key in _RUN_FIELDS}
    if run != {key: runtime_metadata[key] for key in _RUN_FIELDS}:
        raise ValueError("Both bundles must identify the same sealed Evaluation run and lifecycle timestamps.")
    manifest = {
        "format": archive_format,
        "run": run,
        "report": {
            "revision": report_metadata["revision"],
            "report_digest": report_metadata["report_digest"],
            "observed_at": report_metadata["observed_at"],
        },
        "runtime": {
            "archive_digest": runtime_metadata["archive_digest"],
            "observed_at": runtime_metadata["observed_at"],
        },
        "members": members,
    }
    manifest["archive_digest"] = request_digest(manifest)
    return manifest


def _copy_shards(source, target):
    from . import evaluation_runtime_shards as shards

    if not stat.S_ISDIR(source.lstat().st_mode):
        raise ValueError("Evaluation runtime shards require an ordinary directory.")
    target.mkdir(mode=0o700)
    manifest_path = target / shards._MANIFEST
    members = {shards._MANIFEST: _copy(source / shards._MANIFEST, manifest_path, shards._MANIFEST_LIMIT)}
    manifest = _canonical(shards._read_file(manifest_path, shards._MANIFEST_LIMIT))
    shards._validate_manifest(manifest)
    shards._verify_inventory(source, manifest["shards"])
    for entry in manifest["shards"]:
        name = shards._part_name(entry["number"])
        members[name] = _copy(source / name, target / name, entry["size"])
    return {f"{target.name}/{name}": checksum for name, checksum in members.items()}


def _validate_copies(report_path, runtime_path, staged, archive_format, *, expected=None, shard=None):
    staged_report = staged / _REPORT_NAME
    staged_runtime = staged / _RUNTIME_NAME[archive_format]
    members = {_REPORT_NAME: _copy(report_path, staged_report, evaluation_report_bundle._ZIP_LIMIT)}
    if archive_format == SHARDED_FORMAT:
        members.update(_copy_shards(runtime_path, staged_runtime))
    else:
        if shard is not None:
            raise ValueError("A shard number requires a sharded runtime archive.")
        members[staged_runtime.name] = _copy(runtime_path, staged_runtime, evaluation_runtime_bundle._ZIP_LIMIT)
    if expected is not None and expected.get("members") != members:
        raise ValueError("Restored Evaluation archive member failed its checksum verification.")
    report = evaluation_report_bundle.read(staged_report)
    if archive_format == SHARDED_FORMAT:
        from . import evaluation_runtime_shards as shards

        metadata, payload = shards._read(staged_runtime, shard)
        runtime = {"metadata": metadata}
        if payload is not None:
            runtime["evidence_json"] = payload
    else:
        runtime = evaluation_runtime_bundle.read(staged_runtime)
    manifest = _paired(report, runtime, members, archive_format)
    if expected is not None and canonical_json_bytes(expected) != canonical_json_bytes(manifest):
        raise ValueError("Restored Evaluation archive manifest differs from the verified bundles.")
    return manifest, report, runtime


def _metadata(manifest, report, runtime):
    metadata = {
        **manifest, "access": "offline", "includes_private": True,
        "integrity_verified": True, "producer_authenticated": False,
        "report_measurements": report["metadata"]["measurement_observations"],
        "report_omitted": report["metadata"]["omitted"],
        "runtime_counts": runtime["metadata"]["counts"],
        "runtime_omitted_counts": runtime["metadata"]["omitted_counts"],
        "runtime_omitted_scope": runtime["metadata"]["omitted_scope"],
    }
    if manifest["format"] == SHARDED_FORMAT:
        metadata["runtime_shards"] = runtime["metadata"]["shards"]
    return metadata


def restore(report_path, runtime_path, destination):
    """Validate matching bundles and publish exact copies in a private directory."""
    destination = Path(destination).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Restore requires a new destination directory: {destination}")
    report_path, runtime_path = Path(report_path).expanduser(), Path(runtime_path).expanduser()
    archive_format = SHARDED_FORMAT if stat.S_ISDIR(runtime_path.lstat().st_mode) else FORMAT
    with tempfile.TemporaryDirectory(prefix=".optpilot-evaluation-archive-", dir=destination.parent) as directory:
        staged = Path(directory)
        manifest, report, runtime = _validate_copies(report_path, runtime_path, staged, archive_format)
        payload = canonical_json_bytes(manifest)
        if len(payload) > _SUMMARY_LIMIT:
            raise ValueError("The restored Evaluation archive manifest exceeds its file size limit.")
        manifest_path = staged / _SUMMARY_NAME
        manifest_path.touch(mode=0o600, exist_ok=False)
        manifest_path.write_bytes(payload)
        # mkdir reserves the destination without replacing another writer's
        # directory. Readers require the manifest, which is published last.
        destination.mkdir(mode=0o700)
        published, created_runtime_directory = [], None
        try:
            if archive_format == SHARDED_FORMAT:
                runtime_directory = destination / _RUNTIME_NAME[archive_format]
                runtime_directory.mkdir(mode=0o700)
                created_runtime_directory = runtime_directory
            for name in (*manifest["members"], _SUMMARY_NAME):
                os.link(staged / name, destination / name)
                published.append(name)
        except BaseException:
            for name in reversed(published):
                (destination / name).unlink()
            if created_runtime_directory is not None:
                created_runtime_directory.rmdir()
            destination.rmdir()
            raise
    return {**_metadata(manifest, report, runtime), "path": str(destination)}


def read(path, *, shard=None):
    """Read a verified archive offline, with runtime metadata and the requested shard for v2."""
    directory = Path(path).expanduser().absolute()
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("A restored Evaluation archive must be an ordinary directory.")
    with _regular_file(directory / _SUMMARY_NAME, _SUMMARY_LIMIT) as source:
        raw = source.read(_SUMMARY_LIMIT + 1)
    if len(raw) > _SUMMARY_LIMIT:
        raise ValueError("The restored Evaluation archive manifest exceeds its file size limit.")
    expected = _canonical(raw)
    if not isinstance(expected, dict) or not isinstance(expected.get("format"), str) or expected["format"] not in _RUNTIME_NAME:
        raise ValueError("Unsupported restored Evaluation archive format.")
    archive_format = expected["format"]
    with tempfile.TemporaryDirectory(prefix="optpilot-evaluation-archive-read-") as staged:
        # Hash and validate the same private snapshots even if the directory
        # is edited by another process while this command is running.
        manifest, report, runtime = _validate_copies(
            directory / _REPORT_NAME, directory / _RUNTIME_NAME[archive_format], Path(staged), archive_format,
            expected=expected, shard=shard,
        )
    return {"metadata": _metadata(manifest, report, runtime), "report": report, "runtime": runtime}


def inspect(path):
    """Verify both bundles and return their identity, counts and omission metadata."""
    return read(path)["metadata"]
