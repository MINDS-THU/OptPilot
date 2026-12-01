"""Portable terminal-run snapshots: data-only restore, explicit private-content export."""

from __future__ import annotations

from contextlib import closing
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile

from . import __version__
from ._active_schemas import EXPERIMENT_SCHEMA
from ._database_migrations import open_database
from ._experiment_catalog import GROUPS, MAX_FILE_BYTES, entry_file, safe_path
from ._experiment_store import database, encode, get_review, get_run, now
from ._content_identity import BlobRef, request_digest

FORMAT = "optpilot.experiment-bundle.v1"
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_RECORD_BYTES = 64 * 1024 * 1024
MAX_MEMBERS = 20000
TERMINAL = {"succeeded", "failed", "cancelled"}
# Derived query indexes and schema history are rebuilt by the receiving Core.
TABLES = (
    "versions",
    "version_manifests",
    "version_derivations",
    "reviews",
    "runs",
    "trials",
    "generations",
    "proposals",
    "resource_project",
    "resource_run_plans",
    "resource_activities",
    "harbor_jobs",
    "manual_work",
    "ssh_attempts",
    "external_reports",
    "external_bindings",
    "external_trials",
)
MEMBER = re.compile(r"(?:blobs|replays)/[0-9a-f]{64}\.bin\Z")


def _json(data):
    def unique_pairs(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate JSON object key in experiment bundle.")
            value[key] = item
        return value

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("Nonfinite JSON number in experiment bundle.")
        return result

    return json.loads(
        data,
        object_pairs_hook=unique_pairs,
        parse_float=finite_float,
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Nonfinite JSON value.")),
    )


@lru_cache(maxsize=1)
def _record_columns():
    """Trusted schema determines column names even during inspection-only use."""
    with closing(sqlite3.connect(":memory:")) as db:
        for migration in EXPERIMENT_SCHEMA.migrations:
            db.executescript(migration.sql)
        return {
            table: {
                row[1]: (row[2], bool(row[3] or row[5])) for row in db.execute(f"PRAGMA table_info({table})")
            }
            for table in TABLES
        }


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object.")
    return value


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text.")
    return value


def _integer(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer of at least {minimum}.")


def _state(value, allowed, label):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Invalid {label} state in bundle.")


def _objects(value, label):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{label} must be an array of objects.")
    return value


def _references(value, versions, label):
    if not isinstance(value, list) or any(not isinstance(v, str) or v not in versions for v in value):
        raise ValueError(f"{label} must reference saved versions in the bundle.")


def _metrics(value, label):
    _object(value, label)
    for name, score in value.items():
        _text(name, label + " name")
        try:
            valid = type(score) in (int, float) and math.isfinite(score)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"{label} must contain finite numeric scores.")


def _trial_record(trial, versions, *, imported):
    _object(trial, "Trial record")
    _text(trial.get("id"), "Trial ID")
    for field, kind in [
        ("candidateVersionId", "candidate"),
        ("instanceVersionId", "instance"),
        ("taskVersionId", "task"),
    ]:
        identifier = trial.get(field)
        if (
            not isinstance(identifier, str)
            or identifier not in versions
            or versions[identifier]["kind"] != kind
        ):
            raise ValueError(f"Trial {field} must identify a saved {kind}.")
    allowed = TERMINAL if imported else TERMINAL | {"queued", "running"}
    _state(trial.get("state"), allowed, "trial")
    _metrics(trial.get("metrics"), "Trial metrics")
    _references(trial.get("usedVersionIds", []), versions, "Used trial inputs")
    _references(trial.get("coordinateVersionIds", []), versions, "Trial coordinates")
    for field, minimum in [("repetition", 1), ("seed", 0)]:
        if field in trial:
            _integer(trial[field], "Trial " + field, minimum)
    if not imported and "repetition" not in trial:
        raise ValueError("Native trial repetition is required.")
    attempts = trial.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("Trial attempts must be an array.")
    for attempt in attempts:
        _object(attempt, "Trial attempt")
        _state(attempt.get("state"), allowed, "attempt")
        if "number" in attempt:
            _integer(attempt["number"], "Attempt number", 1)
        if "metrics" in attempt:
            _metrics(attempt["metrics"], "Attempt metrics")
        if "usedVersionIds" in attempt:
            _references(attempt["usedVersionIds"], versions, "Attempt inputs")
        if "runtimeReceipt" in attempt:
            _object(attempt["runtimeReceipt"], "Runtime receipt")
    for record in [trial, *attempts]:
        for field in ("error", "logs", "startedAt", "finishedAt", "externalTrialId", "externalAttemptId"):
            if imported and record is not trial and field == "error":
                # External attempts historically retain arbitrary JSON error details.
                continue
            if field in record and record[field] is not None and not isinstance(record[field], str):
                raise ValueError(f"Trial {field} must be text when present.")


def _snapshot(db, run_id):
    run = dict(get_run(db, run_id))
    if run["state"] not in TERMINAL:
        raise ValueError("Only terminal runs can be bundled. Stop or finish the run first.")
    review = get_review(db, run["review"])
    records = {name: [] for name in TABLES}
    records.update(blobs=[], trial_replays=[])
    size = 0

    def add(table, row):
        nonlocal size
        item = dict(row)
        size += len(encode(item).encode("utf-8")) + 2
        if size > MAX_RECORD_BYTES - 65536:
            raise ValueError("Run metadata exceeds the 64 MiB portable-bundle limit.")
        records[table].append(item)

    add("runs", run)
    add("reviews", {"id": review["id"], "spec": encode(review)})
    for table in TABLES[5:]:
        if table == "resource_project":
            query, args = f"SELECT * FROM {table}", ()
        else:
            query, args = f"SELECT * FROM {table} WHERE run=?", (run_id,)
        for row in db.execute(query, args):
            add(table, row)
    for row in db.execute(
        """SELECT trial,format,digest FROM trial_replays
                             WHERE trial IN (SELECT id FROM trials WHERE run=?) ORDER BY trial""",
        (run_id,),
    ):
        item = dict(row)
        item["member"] = "replays/" + BlobRef.parse(item["digest"]).digest + ".bin"
        add("trial_replays", item)
    pending = list(review["usedVersionIds"])
    pending.extend(row["candidate"] for row in records["proposals"])
    pending.extend(row["version"] for row in records["external_bindings"])
    for table in ("trials", "external_trials"):
        for row in records[table]:
            trial = _json(row["spec"])
            pending.extend(trial.get("usedVersionIds", []))
            pending.extend(trial.get("coordinateVersionIds", []))
            pending.extend(
                trial[key]
                for key in ("candidateVersionId", "instanceVersionId", "taskVersionId")
                if key in trial
            )
    seen, blobs = set(), set()
    while pending:
        vid = pending.pop()
        if vid in seen:
            continue
        seen.add(vid)
        row = db.execute("SELECT * FROM versions WHERE id=?", (vid,)).fetchone()
        if row is None:
            raise ValueError(f"Missing saved input {vid!r}.")
        add("versions", row)
        spec = _json(row["spec"])
        pending.extend(spec["dependencies"])
        blobs.update(spec["fileRefs"].values())
        for row in db.execute("SELECT * FROM version_manifests WHERE version=?", (vid,)):
            add("version_manifests", row)
        for row in db.execute("SELECT * FROM version_derivations WHERE version=?", (vid,)):
            add("version_derivations", row)
            pending.append(row["base"])
    for ref in sorted(blobs):
        add("blobs", {"id": ref, "member": "blobs/" + BlobRef.parse(ref).digest + ".bin"})
    records["versions"].sort(key=lambda row: (row["artifact"], row["revision"]))
    return records


def preview(store, run_id):
    """List the selected export scope without returning private values or file contents."""
    with database(store) as db:
        db.execute("BEGIN")
        records = _snapshot(db, run_id)
    versions = [_json(row["spec"]) for row in records["versions"]]
    return {
        "format": FORMAT,
        "runId": run_id,
        "reviewId": records["reviews"][0]["id"],
        "versions": len(versions),
        "trials": len(records["trials"]) + len(records["external_trials"]),
        "files": sorted({path for version in versions for path in version["fileRefs"]}),
        "privateInstances": sum(bool(version.get("private")) for version in versions),
        "includesRawEvidence": True,
        "requiresPrivateOptIn": True,
        "omitted": [
            "other runs",
            "global resource registry and credentials",
            "external runner job folders",
            "Python interpreter and installed packages",
        ],
    }


def export(store, run_id, output, *, include_private=False):
    if not include_private:
        raise ValueError(
            "Runnable bundles contain frozen source, private inputs and raw evidence. "
            "Review bundle-preview, then pass --include-private to export them. Use report for a summary."
        )
    path = Path(output)
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Output already exists: {path}")
    manifest = {
        "format": FORMAT,
        "coreVersion": __version__,
        "schemaVersion": EXPERIMENT_SCHEMA.version,
        "runId": run_id,
        "createdAt": now(),
        "includesPrivate": True,
        "members": {},
    }
    total = 0
    with database(store) as db:
        db.execute("BEGIN")
        records = _snapshot(db, run_id)
        manifest["reviewId"] = records["reviews"][0]["id"]
        _validate_records(records)
        # The temporary ZIP is on the same volume; publish without overwriting any file.
        with tempfile.TemporaryDirectory(prefix=".optpilot-bundle-", dir=path.absolute().parent) as temp:
            pending = Path(temp) / "bundle.zip"
            pending.touch(mode=0o600)
            with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:

                def write(name, payload):
                    nonlocal total
                    if name in manifest["members"]:
                        return
                    total += len(payload)
                    if (
                        total > MAX_TOTAL_BYTES - 8 * 1024 * 1024
                        or len(manifest["members"]) >= MAX_MEMBERS - 1
                    ):
                        raise ValueError("Portable bundle exceeds its size or file-count limit.")
                    archive.writestr(name, payload)
                    manifest["members"][name] = {
                        "size": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }

                write("records.json", encode(records).encode("utf-8"))
                for table, key, hash_key, limit in (
                    ("blobs", "id", "id", MAX_FILE_BYTES),
                    ("trial_replays", "trial", "digest", MAX_RECORD_BYTES),
                ):
                    for row in records[table]:
                        found = db.execute(
                            f"SELECT length(bytes) FROM {table} WHERE {key}=?", (row[key],)
                        ).fetchone()
                        if found is None or found[0] > limit:
                            raise ValueError("Missing or oversized frozen content in the selected run.")
                        payload = db.execute(
                            f"SELECT bytes FROM {table} WHERE {key}=?", (row[key],)
                        ).fetchone()[0]
                        if str(BlobRef.from_bytes(payload)) != row[hash_key]:
                            raise ValueError("Frozen content failed its identity check.")
                        write(row["member"], payload)
                archive.writestr("manifest.json", encode(manifest))
            # Linking within this filesystem publishes a complete private file,
            # atomically refusing even an output created while export was running.
            os.link(pending, path)
    return {
        "path": str(path.absolute()),
        "runId": run_id,
        "reviewId": manifest["reviewId"],
        "includesPrivate": True,
        "uncompressedBytes": total,
    }


def _validate_records(records):
    if not isinstance(records, dict) or set(records) != set(TABLES) | {"blobs", "trial_replays"}:
        raise ValueError("Unexpected portable record tables.")
    if any(
        not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
        for rows in records.values()
    ):
        raise ValueError("Bundle records must be arrays of objects.")
    columns = _record_columns()
    for table in TABLES:
        for row in records[table]:
            if set(row) != set(columns[table]):
                raise ValueError(f"Unexpected columns in portable {table} records.")
            for name, (kind, required) in columns[table].items():
                value = row[name]
                if value is None and not required:
                    continue
                valid = (
                    isinstance(value, str)
                    if kind == "TEXT"
                    else type(value) is int and -(1 << 63) <= value < (1 << 63)
                )
                if not valid:
                    raise ValueError(f"Invalid {table}.{name} value in portable records.")
    if len(records["runs"]) != 1 or len(records["reviews"]) != 1:
        raise ValueError("A portable bundle must contain exactly one run and review.")
    run, review_row = records["runs"][0], records["reviews"][0]
    _text(run.get("id"), "Run ID")
    _text(run.get("created"), "Run creation time")
    for field in ("cancelled", "generator_used", "generator_done"):
        if run[field] not in (0, 1):
            raise ValueError(f"Invalid run {field} flag.")
    review = _object(_json(review_row["spec"]), "Reviewed selection")
    if run["state"] not in TERMINAL or run["review"] != review_row["id"] or review["id"] != review_row["id"]:
        raise ValueError("Bundle run and review do not agree.")
    if review["id"] != "study-" + request_digest({k: v for k, v in review.items() if k != "id"}):
        raise ValueError("Reviewed selection failed its identity check.")
    versions = {}
    for row in records["versions"]:
        spec = _object(_json(row["spec"]), "Saved version")
        _text(spec.get("id"), "Artifact ID")
        _text(spec.get("name"), "Saved version name")
        _integer(row.get("revision"), "Saved version revision", 1)
        if row["id"] in versions or row["id"] != "v-" + request_digest(spec) or row["artifact"] != spec["id"]:
            raise ValueError("Saved version failed its identity check.")
        if (
            spec["kind"] not in GROUPS.values()
            or not isinstance(spec["dependencies"], list)
            or not isinstance(spec["fileRefs"], dict)
        ):
            raise ValueError("Invalid saved version structure.")
        if "resourceRequirements" in spec:
            _objects(spec["resourceRequirements"], "Version resource requirements")
        if "executableFiles" in spec and (
            not isinstance(spec["executableFiles"], list)
            or any(not isinstance(path, str) for path in spec["executableFiles"])
        ):
            raise ValueError("Executable files must be an array of paths.")
        for path, ref in spec["fileRefs"].items():
            safe_path(path)
            if "\0" in path:
                raise ValueError("NUL is not a valid saved file path.")
            BlobRef.parse(ref)
        if set(spec.get("executableFiles", [])) - spec["fileRefs"].keys():
            raise ValueError("Executable file is not in the frozen snapshot.")
        for field in ("entrypoint", "evaluator"):
            if field in spec and entry_file(spec[field]) not in spec["fileRefs"]:
                raise ValueError("Python entrypoint is not in the frozen snapshot.")
        if "harborTask" in spec:
            safe_path(spec["harborTask"])
        if spec.get("interface"):
            interface_path = str(safe_path(spec["interface"]["entrypoint"]))
            if interface_path not in spec["fileRefs"]:
                raise ValueError("Interface entrypoint is not in the frozen snapshot.")
        versions[row["id"]] = spec
        if spec["kind"] == "task":
            contract = _object(spec.get("decisionContract"), "Task decision contract")
            _text(contract.get("format"), "Task decision format")
            if not isinstance(spec.get("metrics"), list):
                raise ValueError("Task metrics must be an array.")
            for metric in spec["metrics"]:
                if isinstance(metric, dict):
                    _text(metric.get("name"), "Task metric name")
                    if metric.get("direction", "maximize") not in ("maximize", "minimize"):
                        raise ValueError("Invalid task metric direction.")
                else:
                    _text(metric, "Task metric name")
    for field in (
        "candidateVersionIds",
        "instanceVersionIds",
        "taskVersionIds",
        "environmentVersionIds",
        "suiteVersionIds",
        "usedVersionIds",
    ):
        _references(review.get(field), versions, "Reviewed " + field)
    for field in ("title", "runner"):
        _text(review.get(field), "Reviewed " + field)
    for field, minimum in [
        ("plannedTrials", 0),
        ("repetitions", 1),
        ("generationBudget", 0),
        ("seed", 0),
        ("retries", 0),
        ("timeoutSeconds", 1),
    ]:
        if field in review:
            _integer(review[field], "Reviewed " + field, minimum)
    if "plannedTrials" not in review or "repetitions" not in review:
        raise ValueError("Reviewed trial count and repetitions are required.")
    if "generatorVersionId" in review:
        _references([review["generatorVersionId"]], versions, "Reviewed generator")
    if run["generator_used"] and "generatorVersionId" not in review:
        raise ValueError("A used generator must be present in the review.")
    if set(review["usedVersionIds"]) - versions.keys():
        raise ValueError("Bundle is missing reviewed versions.")
    # Iterative traversal avoids recursion limits on a deliberately deep graph.
    visiting, done = set(), set()
    for vid in versions:
        stack = [(vid, False)]
        while stack:
            item, exiting = stack.pop()
            if exiting:
                visiting.remove(item)
                done.add(item)
            elif item not in done:
                if item in visiting or item not in versions:
                    raise ValueError("Missing or cyclic saved dependency.")
                visiting.add(item)
                stack.append((item, True))
                stack.extend((dep, False) for dep in reversed(versions[item]["dependencies"]))
    refs = {ref for spec in versions.values() for ref in spec["fileRefs"].values()}
    if refs != {row["id"] for row in records["blobs"]}:
        raise ValueError("Bundle content does not match its frozen file references.")
    for row in records["blobs"]:
        if (
            set(row) != {"id", "member"}
            or row["member"] != "blobs/" + BlobRef.parse(row["id"]).digest + ".bin"
        ):
            raise ValueError("Invalid frozen-content member.")
    for row in records["trial_replays"]:
        if (
            set(row) != {"trial", "format", "digest", "member"}
            or row["member"] != "replays/" + BlobRef.parse(row["digest"]).digest + ".bin"
        ):
            raise ValueError("Invalid replay member.")
    for table in TABLES:
        if table in {
            "versions",
            "reviews",
            "runs",
            "version_manifests",
            "version_derivations",
            "resource_project",
        }:
            continue
        if any(row["run"] != run["id"] for row in records[table]):
            raise ValueError("Bundle contains records from another run.")
    for row in records["trials"]:
        trial = _json(row["spec"])
        _trial_record(trial, versions, imported=False)
        if (
            trial["id"] != row["id"]
            or trial["candidateVersionId"] != row["candidate"]
            or trial["instanceVersionId"] != row["instance"]
            or trial["repetition"] != row["repetition"]
        ):
            raise ValueError("Trial coordinate does not match its saved record.")
        if set(trial.get("usedVersionIds", []) + trial.get("coordinateVersionIds", [])) - versions.keys():
            raise ValueError("Bundle is missing trial inputs.")
    for row in records["external_trials"]:
        trial = _json(row["spec"])
        _trial_record(trial, versions, imported=True)
        if trial.get("externalTrialId") != row["external_id"]:
            raise ValueError("Imported trial identity does not match its record.")
    for row in records["generations"]:
        generation = _object(_json(row["spec"]), "Generation receipt")
        if generation.get("id") != row["id"]:
            raise ValueError("Invalid generation identity or state.")
        _state(generation.get("state"), TERMINAL | {"running", "queued"}, "generation")
        _references([generation.get("generatorVersionId")], versions, "Generation source")
        _references(generation.get("candidateVersionIds"), versions, "Generated candidates")
        inputs = _object(generation.get("input"), "Generation input")
        for feedback in _objects(inputs.get("feedback", []), "Generation feedback"):
            if "metrics" in feedback:
                _metrics(feedback["metrics"], "Generation feedback metrics")
        if "runtimeReceipt" in generation:
            _object(generation["runtimeReceipt"], "Generation runtime receipt")
    for row in records["external_reports"]:
        metadata = _object(_json(row["metadata"]), "External metadata")
        if (
            set(metadata) != {"executionOrigin", "external", "completedTrials", "usedVersionIds"}
            or metadata["executionOrigin"] != "import"
        ):
            raise ValueError("Invalid external metadata fields or origin.")
        _references(metadata["usedVersionIds"], versions, "External used versions")
        _integer(metadata["completedTrials"], "External completed trials")
        external = _object(metadata["external"], "External coverage")
        for field in ("source", "jobId"):
            _text(external.get(field), "External " + field)
        for field in ("reportedTrials", "importedTrials"):
            _integer(external.get(field), "External " + field)
        count = len(records["external_trials"])
        if (
            metadata["completedTrials"] != count
            or external["importedTrials"] != count
            or count > external["reportedTrials"]
            or external.get("coverage") not in ("summary", "partial", "trials")
        ):
            raise ValueError("External coverage does not agree with retained trials.")
        _object(_json(row["summary"]), "External summary")
    for table in ("resource_run_plans", "resource_activities"):
        for row in records[table]:
            spec = _object(_json(row["spec"]), "Resource record")
            for field in ("claims", "items"):
                if field in spec:
                    _objects(spec[field], "Resource " + field)
            if table == "resource_activities" and row["settlement"] is not None:
                _object(_json(row["settlement"]), "Resource settlement")
    for row in records["manual_work"]:
        _state(row["state"], {"offered", "claimed", "completed", "cancelled"}, "manual work")
        if row["payload"] is not None:
            payload = _object(_json(row["payload"]), "Manual measurement")
            _metrics(payload.get("metrics"), "Manual measurement metrics")
    for row in records["harbor_jobs"]:
        report = _object(_json(row["report"]), "Harbor report")
        _integer(report.get("reportedTrials"), "Harbor reported trials")
        _object(report.get("stats"), "Harbor summary")
    return run, review


def _read_archive(archive):
    entries = archive.infolist()
    if len(entries) > MAX_MEMBERS or len({entry.filename for entry in entries}) != len(entries):
        raise ValueError("Duplicate or excessive ZIP members.")
    total = 0
    for entry in entries:
        if entry.filename not in {"manifest.json", "records.json"} and not MEMBER.fullmatch(entry.filename):
            raise ValueError("Unexpected ZIP member; no paths are extracted.")
        mode = entry.external_attr >> 16
        if stat.S_ISLNK(mode) or entry.is_dir() or entry.flag_bits & 1:
            raise ValueError("Links, directories and encrypted members are not supported.")
        total += entry.file_size
        if entry.file_size > MAX_RECORD_BYTES or total > MAX_TOTAL_BYTES:
            raise ValueError("Portable bundle exceeds its decompressed size limit.")
    if (
        "manifest.json" not in archive.namelist()
        or archive.getinfo("manifest.json").file_size > 8 * 1024 * 1024
    ):
        raise ValueError("Missing or oversized bundle manifest.")
    manifest = _json(archive.read("manifest.json"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != FORMAT
        or type(manifest.get("schemaVersion")) is not int
        or not 1 <= manifest["schemaVersion"] <= EXPERIMENT_SCHEMA.version
        or manifest.get("includesPrivate") is not True
    ):
        raise ValueError("Unsupported portable bundle version or content policy.")
    members = manifest.get("members")
    if (
        not isinstance(members, dict)
        or set(members) != set(archive.namelist()) - {"manifest.json"}
        or "records.json" not in members
    ):
        raise ValueError("ZIP contents differ from the bundle manifest.")
    for name, expected in members.items():
        digest, length = hashlib.sha256(), 0
        identity = hashlib.sha256(b"optpilot/blob/v1\0")
        with archive.open(name) as source:
            while chunk := source.read(65536):
                length += len(chunk)
                if length > MAX_RECORD_BYTES:
                    raise ValueError("ZIP member exceeds its size limit.")
                digest.update(chunk)
                identity.update(chunk)
        if (
            not isinstance(expected, dict)
            or type(expected.get("size")) is not int
            or expected["size"] != length
            or expected.get("sha256") != digest.hexdigest()
        ):
            raise ValueError("Bundle member failed its checksum verification.")
        if MEMBER.fullmatch(name) and name.split("/")[1] != identity.hexdigest() + ".bin":
            raise ValueError("Frozen content failed its domain identity check.")
        if name.startswith("blobs/") and length > MAX_FILE_BYTES:
            raise ValueError("Frozen source exceeds its size limit.")
    records = _json(archive.read("records.json"))
    run, review = _validate_records(records)
    if run["id"] != manifest.get("runId") or review["id"] != manifest.get("reviewId"):
        raise ValueError("Bundle manifest does not match its run and review.")
    required = {"records.json"} | {
        row["member"] for table in ("blobs", "trial_replays") for row in records[table]
    }
    if required != set(members):
        raise ValueError("Unreferenced or missing bundle content.")
    return manifest, records


def inspect(path):
    """Validate a bundle without creating a store or executing any bundled source."""
    try:
        with zipfile.ZipFile(path) as archive:
            manifest, records = _read_archive(archive)
        return {
            "format": FORMAT,
            "runId": manifest["runId"],
            "reviewId": manifest["reviewId"],
            "coreVersion": manifest["coreVersion"],
            "versions": len(records["versions"]),
            "includesPrivate": True,
            "verified": True,
            "integrityVerified": True,
            "producerAuthenticated": False,
            "verificationScope": "checksums, content identities and record structure",
            "note": "Integrity checks do not authenticate the producer or establish that bundled code is safe to execute.",
        }
    except (KeyError, TypeError, zipfile.BadZipFile, RecursionError) as error:
        raise ValueError("Malformed portable experiment bundle.") from error


def restore(path, destination):
    """Create a fresh ledger using trusted schema SQL and parameterized inserts only."""
    destination = Path(destination).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(
            "Restore needs a new directory; existing records are never merged or overwritten."
        )
    try:
        with zipfile.ZipFile(path) as archive:
            manifest, records = _read_archive(archive)
            destination.mkdir(mode=0o700)
            try:
                with closing(open_database(destination / "experiments.sqlite3", EXPERIMENT_SCHEMA)) as db, db:
                    # The bundle never supplies SQL, indexes, triggers or migration history.
                    for table in TABLES:
                        columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                        sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
                        for raw in records[table]:
                            row = dict(raw)
                            if set(row) != set(columns):
                                raise ValueError(f"Unexpected columns in portable {table} records.")
                            if table == "harbor_jobs":
                                # Do not reconnect a restored record to a source machine's live job folder.
                                row["directory"] = str(destination / "unavailable-external-job-files")
                            db.execute(sql, tuple(row[column] for column in columns))
                    for table, hash_key in (("blobs", "id"), ("trial_replays", "digest")):
                        for raw in records[table]:
                            row = dict(raw)
                            payload = archive.read(row.pop("member"))
                            if str(BlobRef.from_bytes(payload)) != row[hash_key]:
                                raise ValueError("Frozen content failed its domain identity check.")
                            row["bytes"] = payload
                            columns = list(row)
                            db.execute(
                                f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                                tuple(row[column] for column in columns),
                            )
                    if (
                        db.execute("PRAGMA foreign_key_check").fetchone()
                        or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                    ):
                        raise ValueError("Restored ledger failed its integrity check.")
                return {
                    "store": str(destination),
                    "runId": manifest["runId"],
                    "reviewId": manifest["reviewId"],
                    "executed": False,
                    "requiresTrustedCode": True,
                    "note": "Global resources, credentials, external job files and Python packages were not restored. Review frozen code before running it.",
                }
            except BaseException:
                shutil.rmtree(destination)
                raise
    except (KeyError, TypeError, zipfile.BadZipFile, RecursionError, sqlite3.Error) as error:
        raise ValueError("Malformed or incompatible portable experiment bundle.") from error
