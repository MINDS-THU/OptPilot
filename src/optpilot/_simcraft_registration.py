"""Commit immutable model definitions and launch records without executing project code."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ._experiment_store import database, read_database, transaction
from .definition_resources import capture_directory, materialize_resource, store_directory, verify_resource
from .definition_store import _definition_record, _read_record, _save_definition_record
from .simcraft import SCHEMA, _Contract, _digest, _json
from .sdk.protocol import _validator


def validate_probe(probe):
    if not isinstance(probe, dict) or set(probe) != {"contract", "simcraft"}:
        raise ValueError("Expected only a contract and SDK identity from the model.")
    document = probe["contract"]
    contract = _Contract(SimpleNamespace(INTERFACE=document["interface"]["spec"],
                                         BINDING=document["binding"], INITIAL_SCHEMA=document["initial_schema"]))
    if contract.document != document:
        raise ValueError("Inconsistent model contract.")
    _validator(document["initial_schema"])
    for validators in contract.operations.values():
        for validator in validators:
            _validator(validator.schema)
    for validator in contract.events.values():
        _validator(validator.schema)
    sdk = probe["simcraft"]
    if (set(sdk) != {"version", "sha256"} or not re.fullmatch(r"[0-9a-f]{64}", sdk["sha256"])
            or not re.fullmatch(r"[0-9a-zA-Z.+-]{1,64}", sdk["version"])):
        raise ValueError("Invalid SDK identity.")
    return {"simcraft": sdk, "contract_sha256": _digest(document)}


def _resources(snapshot, provenance, live):
    with TemporaryDirectory(prefix="simcraft-content-") as directory:
        root = Path(directory)
        source = root / "source"
        snapshot.materialize(source / "project", "model")
        # The callback contract belongs to the Environment. Different
        # installations of that same model have separate launch receipts.
        binding = {"contract_sha256": provenance["contract_sha256"]}
        (source / "binding.json").write_bytes(_json(binding).encode())
        (source / "provider.py").write_bytes(
            b"from optpilot._simcraft_project import serve\nraise SystemExit(serve())\n")
        program = capture_directory(source)
        if live:
            snapshot.materialize(root / "launch", "model", "live")
            return program, capture_directory(root / "launch")
        return program, None


def _save_pair(db, identifier, interface, source, model_id):
    fixed = _save_definition_record(db, _definition_record(interface, identifier + ":interface", None))
    environment = _save_definition_record(db, _definition_record({
        "$schema": SCHEMA, "kind": "Environment", "spec": {
            "environment_interface": fixed["ref"], "mode": "create", "config": {}, "backends": {},
            "implementation": {"command": ["python", "provider.py"], "options_schema": {"type": "null"},
                               "source": source},
        },
    }, identifier + ":environment", model_id))
    return {"interface": fixed["ref"], "environment": environment["ref"], "revision": environment["revision"]}


def _record(db, commit):
    row = db.execute("SELECT payload FROM simcraft_launches WHERE fingerprint=?", (commit,)).fetchone()
    if not row:
        raise ValueError("Missing SimCraft delivery.")
    record = json.loads(row["payload"])
    if _digest(record) != commit:
        raise ValueError("SimCraft delivery failed its integrity check.")
    version, environment = _read_record(db, record["environment"])
    if record["revision"] != version["revision"]:
        raise ValueError("Mismatched environment revision.")
    _read_record(db, record["interface"])
    spec = environment["document"]["spec"]
    if spec["environment_interface"] != record["interface"] or spec["implementation"]["source"] != record["source"]:
        raise ValueError("Mismatched SimCraft environment.")
    return {**record, "commitId": commit}


def _interpreter(executable):
    # Keep local paths out of definitions. Resolve aliases such as python3 and
    # python3.11 in the same installation, without collapsing separate slots.
    path = Path(executable)
    if not path.is_absolute():
        raise ValueError("Expected an absolute managed Python path.")
    path = path.resolve(strict=True)
    return _digest([os.path.normcase(str(path)), sha256(path.read_bytes()).hexdigest()])


def commit_snapshot(store, snapshot, probe, *, workspace, revision, recipe, trial=None, tests=0, guard=None,
                    python_executable=None):
    """Only the local host supplies verified scope and trial data. No callback deployment here."""
    provenance = validate_probe(probe)
    if (not isinstance(workspace, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", workspace)
            or type(revision) is not int or revision <= 0 or type(tests) is not int or tests < 0
            or not isinstance(recipe, str) or not recipe):
        raise ValueError("Invalid registration scope or deployment.")
    if trial is not None and (not isinstance(trial, dict) or not trial or not snapshot.live):
        raise ValueError("A trial requires a live view and host observations.")
    runtime = _interpreter(python_executable) if python_executable is not None else None
    program, launch = _resources(snapshot, provenance, bool(trial and snapshot.live))
    with database(store) as db, transaction(db):
        source = store_directory(db, *program)
        # A project may link multiple workspaces with the same local model ID.
        # Keep their revision histories separate in the primary project's ledger.
        identifier = snapshot.identity + "@" + workspace
        pair = _save_pair(db, identifier, probe["contract"]["interface"], source, snapshot.identity)
        delivery = {**pair, "title": snapshot.title, "workspaceId": workspace, "runtimeRevision": revision,
                    "recipe": recipe, "digest": snapshot.digest, "source": source,
                    "interpreterDigest": runtime, "simcraft": provenance["simcraft"],
                    "initialSchema": probe["contract"]["initial_schema"],
                    "live": snapshot.live if launch else None, "tests": tests,
                    "resources": store_directory(db, *launch) if launch else None,
                    "model": "passed", "controls": "observed" if launch else "unverified",
                    "evidence": trial if launch else None}
        fingerprint = _digest(delivery)
        db.execute("""CREATE TABLE IF NOT EXISTS simcraft_launches(
            fingerprint TEXT PRIMARY KEY, environment TEXT NOT NULL REFERENCES versions(id),
            workspace TEXT NOT NULL, payload TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS simcraft_selected(
            environment TEXT NOT NULL, workspace TEXT NOT NULL, fingerprint TEXT NOT NULL
            REFERENCES simcraft_launches(fingerprint), PRIMARY KEY(environment,workspace))""")
        inserted = db.execute("INSERT OR IGNORE INTO simcraft_launches VALUES(?,?,?,?)",
                   (fingerprint, pair["environment"], workspace, _json(delivery)))
        # An old successful request may be retried after a newer UI was
        # selected. Recover the original receipt without changing the selection.
        if inserted.rowcount:
            db.execute("INSERT OR REPLACE INTO simcraft_selected VALUES(?,?,?)",
                       (pair["environment"], workspace, fingerprint))
        result = _record(db, fingerprint)
        if guard is not None:
            guard()
        return result


def selected(store, environment=None, workspace=None):
    if not (Path(store) / "experiments.sqlite3").is_file():
        return None
    with read_database(store) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='simcraft_selected'").fetchone():
            return None
        row = db.execute("""SELECT fingerprint FROM simcraft_selected
            WHERE (? IS NULL OR environment=?) AND (? IS NULL OR workspace=?)
            ORDER BY rowid DESC LIMIT 1""", (environment, environment, workspace, workspace)).fetchone()
        if not row:
            return None
        result = _record(db, row["fingerprint"])
        if ((environment and result["environment"] != environment)
                or (workspace and result["workspaceId"] != workspace)):
            raise ValueError("Mismatched launch reference.")
        return result


def callback_schema(store, environment, executable, declared):
    """Resolve deployment only at the first POSIX host launch for a saved model."""
    record = selected(store, environment)
    if record is None:
        return declared
    if os.name != "posix":
        raise NotImplementedError("The callback Adapter host requires POSIX sockets and locks.")
    if record["interpreterDigest"] is None or record["interpreterDigest"] != _interpreter(executable):
        raise ValueError("Use the registered workspace Python for this SimCraft callback.")
    from ._simcraft_project import _sdk_identity

    if record["simcraft"] != _sdk_identity():
        raise ValueError("The installed SimCraft SDK differs from the registered deployment.")
    expected = record["initialSchema"]
    if declared is not None and _json(declared) != _json(expected):
        raise ValueError("Initialization schema differs from the registered SimCraft model.")
    return expected


def restore(store, environment, commit, target):
    record = selected(store, environment)
    if not record or record["commitId"] != commit or not record["resources"]:
        raise ValueError("The selected live version has changed. Reopen the environment.")
    with read_database(store) as db:
        model = verify_resource(db, record["source"])
        launch = verify_resource(db, record["resources"])
    model_files = {entry["path"][8:]: entry["blob"] for entry in model["entries"]
                   if entry["kind"] == "file" and entry["path"].startswith("project/")}
    files = {entry["path"]: entry["blob"] for entry in launch["entries"] if entry["kind"] == "file"}
    if not model_files or not model_files.items() <= files.items():
        raise ValueError("Launch content differs from the saved model.")
    materialize_resource(store, record["resources"], target, writable=True)
    return record
