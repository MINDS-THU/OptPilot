"""Exercise the immutable registered provider in the actual staged interpreter."""
import json
from pathlib import Path
import select
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from optpilot._simcraft_project import _sdk_identity, load_project
from optpilot._simcraft_registration import commit_snapshot, selected
from optpilot._simcraft_snapshot import capture
from optpilot.callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host
from optpilot.simcraft import describe


def check(root):
    store = root / ".optpilot/experiments"
    with load_project(root) as model:
        probe = {"simcraft": _sdk_identity(), "contract": describe(model)}
        initial = model.INITIAL
    source = capture(root)
    with patch("optpilot.callback_adapter_runtime.resolve_callback_host", side_effect=AssertionError):
        registered = commit_snapshot(store, source, probe, workspace="ws", revision=1,
                                     recipe="primary", python_executable=sys.executable)
    assert str(sys.executable) not in json.dumps(registered)
    environment = registered["environment"]
    # The author tree can be gone. Only the immutable program may run.
    (root / "model.py").unlink()
    options = {"deployment": {"environment_version": environment}}
    for wrong in ({"initialization_schema": {"type": "null"}}, {"python_executable": str(root / "wrong")}):
        try:
            resolve_callback_host(store, environment, **options, **wrong)
        except ValueError:
            pass
        else:
            raise AssertionError("Accepted a different deployment")
    resolution = resolve_callback_host(store, environment, **options)
    assert resolution["interpreter"]["path"] == sys.executable
    assert resolution["initialization_schema"] == probe["contract"]["initial_schema"]
    host = CallbackAdapterHost(store, environment, state_dir=root / "provider", coordinator_id="check",
                               resolution=resolution, **options)
    try:
        request = {"id": "one", "method": "open", "params": {
            "mode": "create", "config": {}, "initial": initial, "events": ["queue_tick"]}}
        host.process.stdin.write(json.dumps(request).encode() + b"\n")
        assert select.select([host.process.stdout], [], [], 15)[0], "Callback did not respond"
        reply = json.loads(host.process.stdout.readline(1024 * 1024))
        assert reply["outcome"] == "ok", reply
        assert reply["value"]["connection_id"]
    finally:
        host.close()
    assert host.process.returncode is not None
    assert registered == selected(store, environment)
    for wrong in [dict(python_executable=Path(__file__).resolve()), dict(python_executable=sys.executable)]:
        if wrong["python_executable"] == sys.executable:
            probe["simcraft"]["sha256"] = "0" * 64
        commit_snapshot(store, source, probe, workspace="ws", revision=2, recipe="changed", **wrong)
        try:
            resolve_callback_host(store, environment, **options)
        except ValueError as error:
            assert "registered" in str(error)
        else:
            raise AssertionError("Accepted a different interpreter or SDK")
    print("POSIX callback verified, provider connected and closed, drift rejected")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
