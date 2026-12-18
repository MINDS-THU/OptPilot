"""Private identity/storage checks for registration-only shared deployments.

No provider is constructed here. A saved binding is provenance, not a native
readiness claim. The future group controller must revalidate it before effects.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import local_evaluation as local
from ._content_identity import canonical_json_bytes, request_digest
from ._evaluation_requests import _read_request
from ._evaluation_store import fixed_definition
from ._experiment_store import read_database as _read_database
from .definition_resources import verify_resource
from .definition_store import _validate_runtime_settings
from .definition_validation import DEFINITION_SCHEMA, validate_definition_document
from .sdk.protocol import _validator


FORMAT = "optpilot.local-shared-registration.v2"
MEMBER_FORMAT = "optpilot.local-shared-member-intent.v2"
OWNER_FORMAT = "optpilot.local-shared-member-owner.v1"
_REF = re.compile(r"v-[0-9a-f]{64}\Z")
_status_read = ContextVar("shared_status_read", default=None)


class _StatusSnapshotChanged(Exception):
    """A failed read may combine newer external files with an older ledger."""

    def __init__(self, original):
        super().__init__(str(original))
        self.original = original


@contextmanager
def status_snapshot(store):
    """Reuse successful fixed-member checks only inside one read transaction.

    Status has no native or ledger effects. Dynamic run/connection facts and
    filesystem identities are still checked on every read. The context is
    discarded on both return and exception; later polls open a new snapshot.
    """
    store = path(store)
    current = _status_read.get()
    if current is not None and current[0] == store:
        yield
        return
    with _read_database(store) as db:
        # The reader's schema check has already pinned this transaction;
        # data_version stays with that snapshot until it ends.
        version = db.execute("PRAGMA data_version").fetchone()[0]
        token = _status_read.set((store, db, {}))
        try:
            yield
        except ValueError as error:
            # Only an external commit permits the public entry to restart.
            # This ends a failed read transaction, never a caller's outer one.
            db.rollback()
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                raise _StatusSnapshotChanged(error) from error
            raise
        finally:
            _status_read.reset(token)


@contextmanager
def read_database(store):
    current = _status_read.get()
    if current is not None and path(store) == current[0]:
        yield current[1]
    else:
        with _read_database(store) as db:
            yield db


class OwnerSystemUnavailable(ValueError):
    """No currently open owner exists for a new member; no repair is implied."""


def shape(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"Malformed {label}.")
    return value


def digest(label, value):
    return label + ":sha256:" + hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def same(left, right):
    """JSON identities retain distinctions hidden by Python equality (True/1)."""
    return canonical_json_bytes(left) == canonical_json_bytes(right)


def path(value):
    if not isinstance(value, (str, Path)):
        raise ValueError("Registration paths must be absolute ordinary paths.")
    result = Path(value)
    if not result.is_absolute() or result != result.resolve() or ".." in result.parts:
        raise ValueError("Registration paths must be canonical and cannot traverse symbolic links.")
    return result


def scope(store, state_dir, group_id):
    store, directory = path(store), path(state_dir)
    local._directory(store)
    for suffix in ("", "-journal", "-wal", "-shm"):
        path(store / ("experiments.sqlite3" + suffix))
    local._text(group_id, "group_id", 128)
    # Merely reading a missing registry must never create a directory or lock.
    registry = store / ".local-shared-registrations" / hashlib.sha256(group_id.encode()).hexdigest()
    path(registry)
    return store, directory, registry


def fixed_member(db, member, *, role, directory, review_required=True):
    fields = ("run_id", "evaluation_ref", "runtime", "environment", "state_dir", "providers")
    shape(member, (*fields, "review") if review_required else fields, "shared member")
    local._text(member["run_id"], "run_id")
    if not isinstance(member["evaluation_ref"], str) or not _REF.fullmatch(member["evaluation_ref"]):
        raise ValueError("A shared member requires a fixed Evaluation reference.")
    if path(member["state_dir"]) != directory / "members" / role:
        raise ValueError("Member state must use its original group role directory.")
    current = _status_read.get()
    cache = current[2] if current is not None and current[1] is db else None
    key = (role, str(directory), review_required, canonical_json_bytes(member))
    if cache is not None and key in cache:
        return deepcopy(cache[key])
    document, validation = _validate_runtime_settings(db, member["runtime"], member["evaluation_ref"])
    if not validation.valid:
        raise ValueError("Invalid fixed member Evaluation or RuntimeSettings.")
    name = member["environment"]
    if not isinstance(name, str) or len(name.encode()) > 2048 or name not in document["spec"]["environments"]:
        raise ValueError("Member Environment must select an original fixed reference.")
    ref = document["spec"]["environments"][name]
    environment = fixed_definition(db, ref, "Environment")["spec"]
    if environment["mode"] != ("create" if role == "owner" else "connect"):
        raise ValueError("Shared owner requires create; peer requires connect.")
    providers = shape(member["providers"], ("functions", "procedure", "candidate"), "member provider bindings")
    for name, binding in providers.items():
        if binding is None and name == "candidate":
            continue
        shape(binding, ("adapter", "config", "credentials"), "fixed Backend binding")
        probe = {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings",
                 "spec": {"backends": {"probe": binding}, "participants": {}}}
        if not validate_definition_document(probe).valid:
            raise ValueError("Malformed fixed Backend binding.")
        verify_resource(db, binding["adapter"]["source"])
    for settings in member["runtime"]["spec"]["participants"].values():
        selected = settings.get("candidate")
        if selected is not None and not same(member["runtime"]["spec"]["backends"][selected], providers["candidate"]):
            raise ValueError("Candidate binding differs from the fixed RuntimeSettings.")
    if review_required:
        from ._local_shared_providers import validate_review

        review = validate_review(member["review"])
        expected = {"role": role, "group_state_dir": str(directory), **{key: member[key]
                    for key in ("run_id", "evaluation_ref", "runtime", "environment")}}
        if (any(not same(review["inputs"][key], value) for key, value in expected.items())
                or not same(review["providers"], providers)):
            raise ValueError("Shared member differs from its exact successful provider review.")
    result = ref, environment
    if cache is not None and len(cache) < 8:
        cache[key] = deepcopy(result)
    return result


def host_binding(db, value, owner, environment_ref, environment, directory):
    shape(value, ("state_dir", "coordinator_id", "resolution"), "shared host binding")
    expected = directory / "members" / "owner" / "controller-state" / "adapter"
    if path(value["state_dir"]) != expected or value["coordinator_id"] != "coordinator:" + owner["run_id"]:
        raise ValueError("Shared host must preserve the original owner runner state and coordinator.")
    resolution = shape(value["resolution"], ("format", "environment_version", "configuration", "program",
        "runtime_source", "interpreter", "initialization_schema"), "Callback host resolution")
    if (resolution["format"] != "optpilot.callback-adapter-host.v1"
            or resolution["environment_version"] != environment_ref
            or not same(resolution["program"], environment["implementation"])
            or not same(resolution["configuration"], {"run_id": owner["run_id"], "environment_version": environment_ref})):
        raise ValueError("Shared host resolution differs from its original fixed owner.")
    interpreter = shape(resolution["interpreter"], ("path", "sha256", "version", "prefix", "dependencies"), "host interpreter")
    # A configured virtualenv interpreter may be a symlink. Preserve that path
    # exactly; resolving it could change the Python prefix during later launch.
    executable = interpreter["path"]
    if not isinstance(executable, str) or not Path(executable).is_absolute() or os.path.abspath(executable) != executable:
        raise ValueError("The fixed interpreter requires an absolute normalized path.")
    if not isinstance(interpreter["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", interpreter["sha256"]):
        raise ValueError("Malformed interpreter digest.")
    for key in ("version", "prefix"):
        local._text(interpreter[key], "interpreter " + key, 4096)
    if not isinstance(interpreter["dependencies"], dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in interpreter["dependencies"].items()):
        raise ValueError("Malformed fixed interpreter dependencies.")
    _validator(resolution["initialization_schema"])
    verify_resource(db, resolution["runtime_source"])


def validate_group(value, store, directory, group_id):
    shape(value, ("format", "store", "state_dir", "group_id", "owner", "host_binding", "registration_id", "created_at"), "group intent")
    if (value["format"] != FORMAT or value["store"] != str(store) or value["state_dir"] != str(directory)
            or value["group_id"] != group_id):
        raise ValueError("Shared group belongs to another ledger, directory or identity.")
    base = {key: item for key, item in value.items() if key not in ("registration_id", "created_at")}
    if value["registration_id"] != digest("shared-registration", base):
        raise ValueError("Shared registration identity changed.")
    local._text(value["created_at"], "created_at", 64)
    with read_database(store) as db:
        ref, environment = fixed_member(db, value["owner"], role="owner", directory=directory)
        host_binding(db, value["host_binding"], value["owner"], ref, environment, directory)
        review = value["owner"]["review"]
        if (review["inputs"]["store"] != str(store) or not same(review["host_binding"], value["host_binding"])
                or review["system_binding"] is not None or review["inputs"]["system_binding"] is not None
                or review["inputs"]["owner_host_binding"] is not None):
            raise ValueError("Owner provider review differs from the original group host or ledger.")
    return value


def member_intent(group, member, role, system):
    base = {"format": MEMBER_FORMAT, "registration_id": group["registration_id"],
            "role": role, "member": member, "system": system}
    return {**base, "member_id": digest("shared-member", base)}


def validate_intent(group, value, role):
    shape(value, ("format", "registration_id", "role", "member", "system", "member_id"), "member intent")
    if not same(value, member_intent(group, value["member"], role, value["system"])):
        raise ValueError("Member intent identity changed.")
    directory = Path(group["state_dir"])
    with read_database(group["store"]) as db:
        _, environment = fixed_member(db, value["member"], role=role, directory=directory)
        if role == "owner":
            if not same(value["member"], group["owner"]) or value["system"] is not None:
                raise ValueError("Owner intent differs from the original group.")
        else:
            system = shape(value["system"], ("system_id", "connection_id", "open_journal_id", "provider_id",
                "coordinator_id", "open_result_digest"), "original system binding")
            for key, item in system.items():
                local._text(item, key)
            if value["member"]["run_id"] == group["owner"]["run_id"]:
                raise ValueError("Owner and peer must have distinct run identities.")
            if not same(environment["config"], {"system_id": system["system_id"]}):
                raise ValueError("Peer fixed Environment selects another system.")
            review = value["member"]["review"]
            if (review["inputs"]["store"] != group["store"] or not same(review["host_binding"], group["host_binding"])
                    or not same(review["inputs"]["owner_host_binding"], group["host_binding"])
                    or not same(review["system_binding"], system) or not same(review["inputs"]["system_binding"], system)):
                raise ValueError("Peer provider review differs from the original host or confirmed system.")
    return value


def owner_record(group, intent):
    member = intent["member"]
    return {"format": OWNER_FORMAT, "controller_kind": "shared-registration",
        "store": group["store"], "state_dir": member["state_dir"], "run_id": member["run_id"],
        "evaluation_ref": member["evaluation_ref"], "group_id": group["group_id"],
        "group_state_dir": group["state_dir"], "registration_id": group["registration_id"],
        "member_id": intent["member_id"], "role": intent["role"]}


def validate_member_run(group, intent):
    """An allocated/admitted run must retain the fixed future runner provenance."""
    member = intent["member"]
    with read_database(group["store"]) as db:
        row = db.execute("SELECT * FROM evaluation_runs WHERE id=?", (member["run_id"],)).fetchone()
        if row is None:
            return
        if row["evaluation_version"] != member["evaluation_ref"] or not same(json.loads(row["runtime_json"]), member["runtime"]["spec"]):
            raise ValueError("Saved shared run inputs differ from its fixed member intent.")
        if row["admitted_at"] is None:
            return
        resolution = json.loads(row["resolution_json"])
        actual = resolution.get("interaction")
        host = group["host_binding"]
        expected = {"state_dir": str(Path(member["state_dir"]) / "controller-state"),
            "coordinator_id": host["coordinator_id"], "host": host["resolution"],
            "procedure_backend": member["providers"]["procedure"], "function_backend": member["providers"]["functions"],
            "candidate_backend": member["providers"]["candidate"],
            "procedure_description": member["review"]["descriptions"]["procedure"],
            "function_description": member["review"]["descriptions"]["functions"],
            "candidate_description": member["review"]["descriptions"]["candidate"]}
        if intent["role"] == "peer":
            expected["shared_host"] = {"state_dir": host["state_dir"], "provider_id": intent["system"]["provider_id"]}
        if (not isinstance(actual, dict) or any(key not in actual or not same(actual[key], value) for key, value in expected.items())
                or (intent["role"] == "owner" and "shared_host" in actual)):
            raise ValueError("Saved shared run host or providers differ from its fixed registration.")


def owner_path(group, intent):
    return path(Path(group["store"]) / ".local-evaluation-owners" / hashlib.sha256(intent["member"]["run_id"].encode()).hexdigest())


@contextmanager
def claim_member(group, intent):
    """Share the existing local owner lock, but use an explicitly distinct record."""
    directory = local._directory(owner_path(group, intent), create=True)
    descriptor = os.open(directory / ".owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Member ownership lock must be an ordinary file.")
        try:
            local.fcntl.flock(descriptor, local.fcntl.LOCK_EX | local.fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("This member ownership is being registered.") from error
        expected = owner_record(group, intent)
        existing = local._read_json(directory / "owner.json")
        if existing is not None and not same(existing, expected):
            raise ValueError("Run is owned by another local or shared controller.")
        if existing is None:
            with read_database(group["store"]) as db:
                if db.execute("SELECT 1 FROM evaluation_runs WHERE id=?", (intent["member"]["run_id"],)).fetchone():
                    raise ValueError("Existing run without this shared ownership cannot be claimed.")
            local._write_json(directory, "owner.json", expected, exclusive=True)
        yield
    finally:
        local.fcntl.flock(descriptor, local.fcntl.LOCK_UN)
        os.close(descriptor)


def confirmed_owner_system(group, *, require_open=True):
    """Read the sole original owner's confirmed open; never inspect providers."""
    with read_database(group["store"]) as db:
        owner_ref, original = fixed_member(db, group["owner"], role="owner", directory=Path(group["state_dir"]))
        return _confirmed_owner_system(db, group, owner_ref, original, require_open=require_open)


def confirmed_system(group, peer, *, require_open=True, unreviewed_peer=False):
    """Validate a fixed peer against original owner evidence in one snapshot."""
    with read_database(group["store"]) as db:
        owner_ref, original = fixed_member(db, group["owner"], role="owner", directory=Path(group["state_dir"]))
        _, connected = fixed_member(db, peer, role="peer", directory=Path(group["state_dir"]),
                                    review_required=not unreviewed_peer)
        config = shape(connected["config"], ("system_id",), "peer system selection")
        system_id = local._text(config["system_id"], "system_id")
        if any(not same(connected[key], original[key]) for key in ("implementation", "environment_interface", "backends")):
            raise ValueError("Peer must preserve the original Callback implementation, interface and Backends.")
        system = _confirmed_owner_system(db, group, owner_ref, original, require_open=require_open)
        if system["system_id"] != system_id:
            raise ValueError("Peer requires the original owner system in this ledger.")
        return system


def _confirmed_owner_system(db, group, owner_ref, original, *, require_open):
    owner = group["owner"]
    run = db.execute("SELECT * FROM evaluation_runs WHERE id=?", (owner["run_id"],)).fetchone()
    if run is None:
        raise OwnerSystemUnavailable("Owner has no admitted run with its fixed inputs.")
    if (run["evaluation_version"] != owner["evaluation_ref"]
            or not same(json.loads(run["runtime_json"]), owner["runtime"]["spec"])):
        raise ValueError("Owner run differs from its original fixed inputs.")
    if run["admitted_at"] is None:
        raise OwnerSystemUnavailable("Owner has no admitted run with its fixed inputs.")
    rows = db.execute("SELECT c.*,s.coordinator_id FROM evaluation_connections c JOIN evaluation_systems s USING(system_id) "
        "WHERE c.evaluation_run_id=? AND c.environment_version=?", (owner["run_id"], owner_ref)).fetchall()
    if not rows:
        raise OwnerSystemUnavailable("Owner has no confirmed original connection in this ledger.")
    if len(rows) != 1 or rows[0]["evaluation_run_id"] != owner["run_id"]:
        raise ValueError("Peer requires one original owner connection in this ledger.")
    connection = rows[0]
    system_id = local._text(connection["system_id"], "system_id")
    if require_open and (connection["disconnected_at"] is not None or connection["termination_confirmed_at"] is not None
            or run["activity_ended_at"] is not None or run["sealed_at"] is not None or run["launch_rejected_at"] is not None):
        raise OwnerSystemUnavailable("The original owner is no longer available for a new peer.")
    if require_open:
        for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='adapter' "
                "AND evaluation_run_id=? AND connection_id=? AND method='close'",
                (owner["run_id"], connection["connection_id"])):
            closing = _read_request(db, row["journal_id"])
            if (closing["params"].get("connection_id") == connection["connection_id"]
                    and closing["params"].get("action") in ("terminate", "disconnect")
                    and (closing["terminal"] is None or closing["terminal"]["outcome"] == "ok")):
                raise OwnerSystemUnavailable("The original owner already has a pending or confirmed close intent.")
    host = group["host_binding"]
    if connection["coordinator_id"] != host["coordinator_id"]:
        raise ValueError("Owner coordinator differs from the original group.")
    opened = _read_request(db, connection["open_journal_id"])
    terminal = opened["terminal"]
    marker = opened["progress"].get("adapter_transport")
    binding = json.loads(connection["resolution_json"])
    if (opened["evaluation_run_id"] != owner["run_id"] or opened["environment_version"] != owner_ref
            or opened["channel"] != "adapter" or opened["method"] != "open" or opened["params"].get("mode") != "create"
            or not same(opened["params"].get("config"), original["config"])
            or not isinstance(terminal, dict) or terminal.get("outcome") != "ok"
            or not isinstance(marker, dict) or not same(marker.get("binding"), binding)
            or not same(binding.get("deployment"), host["resolution"])
            or marker.get("received", {}).get("result_digest") != request_digest(terminal)):
        raise ValueError("Owner has no confirmed open receipt from the original deployment.")
    provider_id = local._text(binding.get("provider_id"), "provider_id")
    session = terminal["value"]
    if (not same(session, json.loads(connection["session_json"])) or session["system_id"] != system_id
            or session["connection_id"] != connection["connection_id"] or session["coordinator_id"] != host["coordinator_id"]):
        raise ValueError("Original open receipt and saved session disagree.")
    return {"system_id": system_id, "connection_id": connection["connection_id"],
        "open_journal_id": opened["journal_id"], "provider_id": provider_id,
        "coordinator_id": host["coordinator_id"], "open_result_digest": request_digest(terminal)}
