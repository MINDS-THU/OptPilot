"""An independent, single-owner SimCraft factory with durable Callback state.

The service runs trusted deterministic simulations only. One Core coordinator
owns the POSIX relay at a time. It may create many worlds and connect multiple
logical participants. No Core database, device or backend is opened by the
service. The original SDK request journal and outbox stay with the factory.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import stat
import sys
import tempfile
import threading
from uuid import uuid4

from ._batch_adapter_host_rpc import Peer
from ._callback_receipts import ACKNOWLEDGE_V2_CAPABILITY, ACKNOWLEDGE_V2_ENV
from .sdk.protocol import DEFAULT_MAX_LINE_BYTES, decode_json, encode_json, validate_request
from .simcraft import SCHEMA, _digest, _json, load_project, register_project


_LAUNCHER = """from pathlib import Path
import sys
root = Path(__file__).resolve().parent
sys.path.insert(0, str(root / 'runtime'))
from optpilot.simcraft_service import serve
serve(root)
"""


def _tree_digest(root):
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("Factory source must not contain symlinks")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _digest(files)


def _private(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Use a private factory directory owned by the current user")
    return root / "factory.sock"


def register_service(directory, store, service_dir, *, files=(), name="factory"):
    """Freeze a SimCraft program and prepare a new private, locally owned factory.

    Launch service_command independently. Reuse the original registration and
    directory across restarts. New systems require distinct SDK open identities.
    """
    from .callback_adapter_runtime import resolve_callback_host
    from .definition_resources import freeze_directory, materialize_resource
    from .definition_store import register_definition

    if os.name != "posix":
        raise NotImplementedError("The local factory requires POSIX sockets")
    root = Path(service_dir).expanduser().resolve()
    if len(os.fsencode(root / "factory.sock")) >= 104:
        raise ValueError("Use a shorter private Unix socket path")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    _private(root)
    local = register_project(directory, store, files=files, name=name)
    original = local["resolution"]
    world = materialize_resource(store, original["program"]["source"], root / "world")
    runtime = materialize_resource(store, original["runtime_source"], root / "runtime")
    endpoint = {"directory": str(root), "service_id": uuid4().hex, "world": _tree_digest(world),
                "runtime": _tree_digest(runtime)}
    with tempfile.TemporaryDirectory(prefix="optpilot-relay-") as tmp:
        source = Path(tmp)
        (source / "endpoint.json").write_text(_json(endpoint), encoding="utf-8")
        (source / "relay.py").write_text(
            "from optpilot.simcraft_service import relay\nraise SystemExit(relay())\n", encoding="utf-8")
        program = {"source": freeze_directory(store, source), "command": ["python", "relay.py"],
                   "options_schema": {"type": "null"}}
    environment = register_definition(store, {"$schema": SCHEMA, "kind": "Environment", "spec": {
        "environment_interface": local["interface"], "implementation": program,
        "mode": "create", "config": {}, "backends": {},
    }}, artifact_id=name + ":factory")["ref"]
    resolution = resolve_callback_host(store, environment, deployment={**original["configuration"],
                                       "service_id": endpoint["service_id"]},
                                       initialization_schema=original["initialization_schema"])
    if resolution["runtime_source"] != original["runtime_source"]:
        raise RuntimeError("Core runtime changed while registering the factory")
    spec = {"endpoint": endpoint, "environment": environment, "program": program,
            "runtime_source": original["runtime_source"], "interpreter": original["interpreter"]}
    (root / "service.json").write_text(_json(spec), encoding="utf-8")
    (root / "start.py").write_text(_LAUNCHER, encoding="utf-8")
    return {"interface": local["interface"], "environment": environment, "resolution": resolution,
            "service_command": [sys.executable, "-I", "-B", str(root / "start.py")]}


def connect_environment(store, environment, system_id, *, name="factory"):
    """Save a connect Environment for a known create version and system ID.

    This declaration grants no control. The active Core transport must verify
    the original open receipt before the shared Evaluation can use it.
    """
    from .definition_store import read_definition, register_definition

    document = read_definition(store, environment, expected_kind="Environment")["document"]
    if document["spec"]["mode"] != "create" or not isinstance(system_id, str) or not system_id.strip():
        raise ValueError("Connect requires a create Environment and its original system ID")
    document["spec"].update(mode="connect", config={"system_id": system_id})
    return register_definition(store, document, artifact_id=name + ":connect")["ref"]


class _Factory:
    def __init__(self, root, spec, provider):
        self.root, self.spec, self.provider = root, spec, provider
        self.lock = threading.Lock()
        self.service = None
        self.owner = None

    def _bootstrap(self, request):
        from .sdk.callback_adapter import CallbackAdapter

        options = request["options"]
        deployment = options["deployment"]
        contract = self.provider.contract.document
        if (request["endpoint"] != self.spec["endpoint"]
                or deployment["environment_version"] != self.spec["environment"]
                or any(deployment[key] != self.spec[key] for key in ("program", "runtime_source", "interpreter"))
                or options["interface"] != contract["interface"]["spec"]
                or options["initialization_schema"] != contract["initial_schema"] or options["config"] != {}):
            raise ValueError("Factory and relay bindings differ")
        if self.service is None:
            owner_file = self.root / "owner.json"
            owner = json.loads(owner_file.read_text(encoding="utf-8")) if owner_file.exists() else None
            directory = self.root / "provider"
            if owner is None and directory.exists():
                raise ValueError("Cannot adopt an existing provider without its factory owner record")
            if owner is not None and (owner["binding"] != _digest(options)
                                      or not all((directory / name).is_file() for name in ("requests.sqlite3", "callback.sqlite3"))):
                raise ValueError("Original factory owner or durable journals are missing")
            service = CallbackAdapter(state_dir=directory, model=self.provider, **options)
            identity = {"binding": _digest(options), "provider_id": service.provider_id}
            if owner is None:
                with owner_file.open("x", encoding="utf-8") as stream:
                    stream.write(_json(identity))
                    stream.flush()
                    os.fsync(stream.fileno())
            elif owner != identity:
                raise ValueError("Factory identity changed")
            self.service, self.owner = service, identity
        if self.owner["binding"] != _digest(options):
            raise ValueError("The factory already belongs to another coordinator")
        methods = {name: {k: v for k, v in method.contract().items() if k != "mode"}
                   for name, method in self.service.methods.items()}
        return {"provider_id": self.service.provider_id, "methods": methods,
                "capabilities": [ACKNOWLEDGE_V2_CAPABILITY]}

    def connection(self):
        attached = False

        def handle(method, params):
            nonlocal attached
            with self.lock:
                if method == "bootstrap" and not attached:
                    announcement = self._bootstrap(params)
                    attached = True
                    return announcement
                if not attached:
                    raise ValueError("Factory relay has not been verified")
                if method == "dispatch":
                    return self.service.dispatcher.dispatch(params)
                if method == "metadata":
                    return self.service.session_metadata(params)
                if method == "sources":
                    return self.service.source_metadata(params["connection_id"], params["message_ids"])
                if method == "acknowledge":
                    return self.service.acknowledge(params)
                if method == ACKNOWLEDGE_V2_CAPABILITY:
                    return self.service.acknowledge_v2(params)
                if method == "acknowledgement_status":
                    return self.service.acknowledgement_status(params)
                raise ValueError("Unknown factory request")

        return handle


def serve(root):
    """Process entrypoint for an explicitly started, trusted local factory."""
    import fcntl

    from ._simcraft_callback import SimCraftCallback
    from ._simcraft_project import _sdk_identity

    address = _private(root)
    spec = json.loads((root / "service.json").read_text(encoding="utf-8"))
    expected = json.loads((root / "world/binding.json").read_text(encoding="utf-8"))
    endpoint = spec["endpoint"]
    if (endpoint["directory"] != str(root) or _sdk_identity() != expected["simcraft"]
            or any(_tree_digest(root / key) != endpoint[key] for key in ("world", "runtime"))):
        raise ValueError("Factory directory, source or SDK differs from the registered version")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (root / "owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if address.is_socket():
            address.unlink()
        with load_project(root / "world/project") as model, closing(SimCraftCallback(model)) as provider:
            if _digest(provider.contract.document) != expected["contract_sha256"]:
                raise ValueError("Factory model contract differs from its imported declaration")
            factory = _Factory(root, spec, provider)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(address))
                address.chmod(0o600)
                listener.listen(2)
                listener.settimeout(0.2)
                peer = None
                try:
                    print("ready", flush=True)
                    while not stop.is_set():
                        try:
                            client, _ = listener.accept()
                        except socket.timeout:
                            continue
                        if peer and not peer.closed.is_set():
                            client.close()
                            continue
                        peer = Peer(client, factory.connection(), workers=1)
                finally:
                    if peer:
                        peer.close()
                        peer.join()
                    with factory.lock:
                        provider.close()
                    address.unlink(missing_ok=True)


def relay():
    """Forward the host's public wire and private receipts without issuing new IDs."""
    endpoint = json.loads(Path("endpoint.json").read_text(encoding="utf-8"))
    address = _private(Path(endpoint["directory"]))
    if not stat.S_ISSOCK(address.lstat().st_mode):
        raise ValueError("The requested factory socket is unavailable")
    descriptor = int(os.environ.pop("OPTPILOT_BATCH_PRIVATE_FD"))
    lock_descriptor = int(os.environ.pop("OPTPILOT_BATCH_LOCK_FD"))
    os.set_inheritable(descriptor, False)
    os.set_inheritable(lock_descriptor, False)
    compact = os.environ.pop(ACKNOWLEDGE_V2_ENV, None) == "1"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(str(address))
        with closing(Peer(sock, lambda *_: None)) as remote:
            with closing(Peer(socket.socket(fileno=descriptor), remote.call)) as host:
                options = host.call("bootstrap", None)
                options.pop("state_dir")
                ready = remote.call("bootstrap", {"options": options, "endpoint": endpoint})
                if not compact:
                    ready.pop("capabilities")
                host.call("ready", ready)
                while True:
                    line = sys.stdin.buffer.readline(DEFAULT_MAX_LINE_BYTES + 1)
                    if not line:
                        return 0
                    if len(line) > DEFAULT_MAX_LINE_BYTES or not line.endswith(b"\n"):
                        return 2
                    request = validate_request(decode_json(line, max_bytes=DEFAULT_MAX_LINE_BYTES))
                    # Only the durable service dispatches or reconciles requests.
                    result = remote.call("dispatch", request)
                    sys.stdout.buffer.write(encode_json(result, max_bytes=DEFAULT_MAX_LINE_BYTES - 1) + b"\n")
                    sys.stdout.buffer.flush()
