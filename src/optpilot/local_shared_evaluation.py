"""Registration-only foundation for a future trusted shared local controller.

These internal APIs persist one owner and at most one peer in the same ledger.
They do not allocate Evaluations, launch hosts, inspect Docker, grant control or
enable shared admission in the existing local entry point. Registration never
asserts runtime readiness. Callers must separately review and qualify deployment.

The ledger registry's create intent is authoritative. Group/member commits are
atomic files; interrupted work is visible and only the same fixed inputs may
finish it. Status never repairs files. Shared run claims use the existing local
owner namespace and lock with a deliberately incompatible controller kind.
"""

from contextlib import contextmanager
from . import local_evaluation as local
from . import _local_shared_registration as storage


def _read_group(store, directory, registry, group_id):
    value = local._read_json(registry / "intent.json")
    if value is None:
        raise ValueError("Original shared registration intent is missing.")
    return storage.validate_group(value, store, directory, group_id)


@contextmanager
def _locks(registry, directory, *, create=False):
    # Both stable ledger identity and chosen private directory are exclusive.
    # This prevents two group IDs from interleaving writes in one directory.
    # These are short registration locks. A future driver must use a separate
    # lifetime lock, so a running owner cannot prevent prepare/join operations.
    for target in (registry.parent, registry, directory):
        storage.path(target)
        local._directory(target, create=create)
    with local._controller_lock(registry), local._controller_lock(directory):
        yield


def _exact_write(directory, name, value):
    existing = local._read_json(directory / name)
    if existing is None:
        local._write_json(directory, name, value, exclusive=True)
    elif not storage.same(existing, value):
        raise ValueError("Shared registration conflicts with original " + name + ".")


def _committed_group(group, directory):
    if _status(group, directory)["phase"] != "registered":
        raise ValueError("Shared owner registration has not committed.")
    intent = storage.member_intent(group, group["owner"], "owner", None)
    _member_state(group, directory, "owner", required=True)
    return intent


def _member_state(group, directory, role, *, required=False):
    intent = local._read_json(directory / (role + "-intent.json"))
    committed = local._read_json(directory / (role + ".json"))
    if intent is None:
        if committed is not None or required:
            raise ValueError("Original shared member intent is missing.")
        return None
    storage.validate_intent(group, intent, role)
    storage.validate_member_run(group, intent)
    if committed is not None and not storage.same(committed, intent):
        raise ValueError("Shared member commit differs from its original intent.")
    claim = local._read_json(storage.owner_path(group, intent) / "owner.json")
    ownership = "owned" if storage.same(claim, storage.owner_record(group, intent)) else "missing" if claim is None else "conflict"
    if (committed is not None or required) and (committed is None or ownership != "owned"):
        raise ValueError("Committed shared member ownership is missing or changed.")
    if role == "peer" and not storage.same(storage.confirmed_system(group, intent["member"], require_open=False), intent["system"]):
        raise ValueError("Peer original open evidence changed.")
    return {"role": role, "member_id": intent["member_id"], "run_id": intent["member"]["run_id"],
        "evaluation_ref": intent["member"]["evaluation_ref"], "environment": intent["member"]["environment"],
        "state": "registered" if committed is not None else "pending", "ownership": ownership,
        "system": intent["system"]}


def _status(group, directory):
    _reject_local_controller_files(directory)
    saved = local._read_json(directory / "group-intent.json")
    if saved is not None and not storage.same(saved, group):
        raise ValueError("Group directory intent differs from its ledger registration.")
    committed = local._read_json(directory / "group.json")
    if committed is not None and (not storage.same(committed, group) or not storage.same(saved, group)):
        raise ValueError("Shared group commit differs from its original intent.")
    owner = _member_state(group, directory, "owner", required=committed is not None)
    peer = _member_state(group, directory, "peer")
    if saved is None and (owner is not None or peer is not None):
        raise ValueError("Original group directory intent is missing.")
    if peer is not None and committed is None:
        raise ValueError("Peer cannot precede committed owner registration.")
    return {"status": "registration_only", "group_id": group["group_id"],
        "registration_id": group["registration_id"], "phase": "registered" if committed is not None else "create_pending",
        "owner": owner, "peer": peer}


def _reject_local_controller_files(directory):
    for root in (directory, directory / "members/owner", directory / "members/peer"):
        for name in ("launch.json", "startup.json", "cancel.json", "controller.json"):
            target = root / name
            if target.exists() or target.is_symlink():
                raise ValueError("Shared registration cannot use an independent local controller directory.")


def _peer_join_allowed(group, directory):
    """A durable group/owner cancellation forbids adding a new dependent run."""
    driver = storage.path(directory / "driver")
    for name in ("group-cancel.json", "owner-cancel.json"):
        if local._read_json(driver / name) is not None:
            # Malformed or foreign cancellation is also fail-closed here; the
            # driver owns strict cancellation decoding and its recovery action.
            raise ValueError("Shared group or owner cancellation prevents new peer registration.")


def create_local_shared_registration(store, *, state_dir, group_id, owner, host_binding):
    """Reserve the original owner without allocating or starting any runtime.

``owner`` fixes run_id/evaluation_ref/runtime/environment/state_dir/providers.
``host_binding`` fixes resolution/coordinator_id/state_dir before startup; its
future provider_id is deliberately absent until a confirmed Core open receipt.
An identical retry completes only original durable intent after interruption.
"""
    local._posix()
    store, directory, registry = storage.scope(store, state_dir, group_id)
    base = {"format": storage.FORMAT, "store": str(store), "state_dir": str(directory),
        "group_id": group_id, "owner": local._json(owner), "host_binding": local._json(host_binding)}
    expected_id = storage.digest("shared-registration", base)
    proposed = local._json({**base, "registration_id": expected_id, "created_at": local._now()})
    storage.validate_group(proposed, store, directory, group_id)
    with _locks(registry, directory, create=True):
        _reject_local_controller_files(directory)
        original = local._read_json(registry / "intent.json")
        if original is not None:
            group = storage.validate_group(original, store, directory, group_id)
            if group["registration_id"] != expected_id:
                raise ValueError("Shared group inputs differ from their original registration.")
            # Validate existing commits before repairing only legitimate
            # pre-commit gaps. A committed member may not lose its intent.
            _status(group, directory)
        else:
            # A foreign group in this directory must fail before we reserve ID.
            if any(item.name != ".controller.lock" for item in directory.iterdir()):
                raise ValueError("State directory already belongs to another shared group.")
            local._write_json(registry, "intent.json", proposed, exclusive=True)
            group = proposed
        _exact_write(directory, "group-intent.json", group)
        intent = storage.member_intent(group, group["owner"], "owner", None)
        _exact_write(directory, "owner-intent.json", intent)
        if local._read_json(directory / "owner.json") is not None:
            _member_state(group, directory, "owner", required=True)
        else:
            with storage.claim_member(group, intent):
                _exact_write(directory, "owner.json", intent)
        _exact_write(directory, "group.json", group)
        return _status(group, directory)


def prepare_local_shared_member(store, *, state_dir, group_id, member):
    """Persist the sole peer intent using the owner's confirmed Core open facts.

This stage does not claim the peer or create a connection. The fixed peer must
already select the original system_id, same interface and Callback program.
"""
    local._posix()
    store, directory, registry = storage.scope(store, state_dir, group_id)
    member = local._json(member)
    with _locks(registry, directory):
        group = _read_group(store, directory, registry, group_id)
        _committed_group(group, directory)
        old = local._read_json(directory / "peer-intent.json")
        if old is not None:
            storage.validate_intent(group, old, "peer")
            if not storage.same(old["member"], member):
                raise ValueError("The single shared peer already has different fixed inputs.")
            _member_state(group, directory, "peer")
            return _status(group, directory)
        _peer_join_allowed(group, directory)
        system = storage.confirmed_system(group, member)
        intent = storage.member_intent(group, member, "peer", system)
        storage.validate_intent(group, intent, "peer")
        _exact_write(directory, "peer-intent.json", intent)
        return _status(group, directory)


def commit_local_shared_member(store, *, state_dir, group_id, expected_member_id):
    """Claim and commit only the original pending peer; never create system work."""
    local._posix()
    local._text(expected_member_id, "expected_member_id", 100)
    store, directory, registry = storage.scope(store, state_dir, group_id)
    with _locks(registry, directory):
        group = _read_group(store, directory, registry, group_id)
        _committed_group(group, directory)
        intent = local._read_json(directory / "peer-intent.json")
        if intent is None:
            raise ValueError("Peer registration intent is missing.")
        storage.validate_intent(group, intent, "peer")
        if intent["member_id"] != expected_member_id:
            raise ValueError("Peer commit does not identify the original intent.")
        if local._read_json(directory / "peer.json") is not None:
            _member_state(group, directory, "peer", required=True)
        else:
            _peer_join_allowed(group, directory)
            if not storage.same(storage.confirmed_system(group, intent["member"]), intent["system"]):
                raise ValueError("Original system evidence changed before peer commit.")
            with storage.claim_member(group, intent):
                _exact_write(directory, "peer.json", intent)
        return _status(group, directory)


def local_shared_registration_status(store, *, state_dir, group_id):
    """Read registration state, including crash gaps; never repair or run anything.

The projection contains identities only, not credentials, runtime options or
authored diagnostics. It says nothing about host liveness or runtime readiness.
"""
    store, directory, registry = storage.scope(store, state_dir, group_id)
    group = _read_group(store, directory, registry, group_id)
    return _status(group, directory)


def local_shared_owner_reference(store, *, state_dir, group_id):
    """Return private confirmed owner evidence for a trusted local controller.

    This read-only result includes the host binding. It is not a public renderer
    projection, a native readiness claim, or permission to join the system.
    """
    store, directory, registry = storage.scope(store, state_dir, group_id)
    group = _read_group(store, directory, registry, group_id)
    _committed_group(group, directory)
    _peer_join_allowed(group, directory)
    system = storage.confirmed_owner_system(group)
    owner = group["owner"]
    return {"registration_id": group["registration_id"],
        "owner": {"run_id": owner["run_id"], "evaluation_ref": owner["evaluation_ref"],
                  "environment": owner["environment"],
                  "environment_ref": group["host_binding"]["resolution"]["environment_version"]},
        "system": system, "host_binding": group["host_binding"]}


def local_shared_peer_reference(store, *, state_dir, group_id, evaluation_ref, runtime, environment):
    """Static selected-peer checks plus original owner evidence; no providers."""
    from ._local_shared_support import validate_shared_member
    from ._evaluation_store import fixed_definition
    from ._experiment_store import read_database

    checked = validate_shared_member(store, evaluation_ref, runtime, role="peer", environment=environment)
    try:
        reference = local_shared_owner_reference(store, state_dir=state_dir, group_id=group_id)
    except storage.OwnerSystemUnavailable:
        return {**checked, "reference": None, "matches": False}
    matches = False
    if checked["supported"]:
        with read_database(store) as db:
            peer = fixed_definition(db, checked["environment_ref"], "Environment")["spec"]
            owner = fixed_definition(db, reference["owner"]["environment_ref"], "Environment")["spec"]
            matches = (peer["config"]["system_id"] == reference["system"]["system_id"]
                       and all(storage.same(peer[key], owner[key]) for key in (
                           "implementation", "environment_interface", "backends")))
    return {**checked, "reference": reference, "matches": matches}


def _reviewed_member(store, directory, review, expected_review_id, role):
    from ._local_shared_providers import validate_review

    review = validate_review(local._json(review))
    inputs = review["inputs"]
    if (review["review_id"] != expected_review_id or inputs["store"] != str(store)
            or inputs["group_state_dir"] != str(directory) or inputs["role"] != role):
        raise ValueError("Reviewed member belongs to another original scope.")
    return {**{key: inputs[key] for key in ("run_id", "evaluation_ref", "runtime", "environment")},
            "state_dir": str(directory / "members" / role), "providers": review["providers"], "review": review}


def _resolve_review(review):
    from ._local_shared_providers import resolve_shared_member_deployment

    arguments = dict(review["inputs"])
    store = arguments.pop("store")
    resolved, _ = resolve_shared_member_deployment(store, expected_review_id=review["review_id"], **arguments)
    if not storage.same(resolved, review):
        raise ValueError("The exact reviewed shared deployment changed.")


def create_reviewed_local_shared_registration(store, *, state_dir, group_id, review, expected_review_id):
    """Resolve a new review once; exact durable retries recover only its intent."""
    store, directory, registry = storage.scope(store, state_dir, group_id)
    owner = _reviewed_member(store, directory, review, expected_review_id, "owner")
    if local._read_json(registry / "intent.json") is None:
        _resolve_review(owner["review"])
    else:
        original = _read_group(store, directory, registry, group_id)
        if not storage.same(original["owner"], owner):
            raise ValueError("Owner retry differs from its original reviewed member.")
    return create_local_shared_registration(store, state_dir=directory, group_id=group_id,
        owner=owner, host_binding=owner["review"]["host_binding"])


def prepare_reviewed_local_shared_member(store, *, state_dir, group_id, review, expected_review_id):
    """Resolve a new peer review; exact pending/committed retries keep identity."""
    store, directory, registry = storage.scope(store, state_dir, group_id)
    member = _reviewed_member(store, directory, review, expected_review_id, "peer")
    group = _read_group(store, directory, registry, group_id)
    _committed_group(group, directory)
    intent = local._read_json(directory / "peer-intent.json")
    if intent is None:
        _resolve_review(member["review"])
    else:
        storage.validate_intent(group, intent, "peer")
        if not storage.same(intent["member"], member):
            raise ValueError("Peer retry differs from its original reviewed member.")
    return prepare_local_shared_member(store, state_dir=directory, group_id=group_id, member=member)


def local_shared_controller_status(store, *, state_dir, group_id):
    """Read bounded registration/driver/Procedure facts without native probes."""
    for attempt in range(2):
        # Recheck linked ledger/sidecar paths before every read transaction.
        store, state_dir, _ = storage.scope(store, state_dir, group_id)
        try:
            with storage.status_snapshot(store):
                return _controller_status(store, state_dir=state_dir, group_id=group_id)
        except storage._StatusSnapshotChanged as changed:
            if attempt:
                raise changed.original from None


def _controller_status(store, *, state_dir, group_id):
    from ._local_shared_driver import shared_driver_status

    registered = local_shared_registration_status(store, state_dir=state_dir, group_id=group_id)
    driven = (shared_driver_status(store, state_dir=state_dir, group_id=group_id)
              if registered["phase"] == "registered" else {})
    result = {"group_id": group_id, "registration_id": registered["registration_id"], "phase": registered["phase"],
              "controller": driven.get("controller", {"active": False}), "cancel": driven.get("cancel")}
    with storage.read_database(store) as db:
        for role in ("owner", "peer"):
            member = registered[role]
            if member is None:
                result[role] = None
                continue
            facts = driven.get("members", {}).get(role, {})
            run, procedure = facts.get("evaluation"), None
            if run is not None and run["procedure_run_id"] is not None:
                actor = db.execute("SELECT state_json IS NULL, json_extract(state_json,'$.status'), "
                    "json_extract(state_json,'$.uncertainty') FROM evaluation_actors WHERE run_id=? AND evaluation_run_id=?",
                    (run["procedure_run_id"], member["run_id"])).fetchone()
                if actor is None:
                    raise ValueError("The original shared Procedure identity is missing.")
                if not actor[0]:
                    if actor[1] not in local._TERMINAL | {"submitted", "accepted", "queued", "running"} or actor[2] not in (0, 1):
                        raise ValueError("Saved shared Procedure status is malformed.")
                    procedure = {"status": actor[1], "uncertainty": bool(actor[2])}
            result[role] = {**{key: member[key] for key in (
                "role", "member_id", "run_id", "evaluation_ref", "environment", "state", "ownership")},
                "evaluation": run, "procedure": procedure, "cancel": facts.get("cancel")}
    return result


def request_local_shared_controller_cancel(store, *, state_dir, group_id, role=None):
    """Persist cancellation and settle only members that never crossed startup.

    Already-started members retain their durable intent for the original driver;
    this short operation never constructs providers or starts controller work.
    """
    from . import _local_shared_driver as driver

    driver.request_shared_cancel(store, state_dir=state_dir, group_id=group_id, role=role)
    gate = driver._Gate(store, state_dir, group_id)
    with gate.locked():
        intents = [gate.committed(item) for item in (("owner", "peer") if role is None else (role,))]
    for intent in intents:
        if intent is not None:
            driver._reject_unstarted(gate, intent)
    driver._settle_cancels(gate)
    return local_shared_controller_status(store, state_dir=state_dir, group_id=group_id)
