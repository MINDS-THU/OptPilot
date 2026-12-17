"""Exercise a registered SimCraft world through two real Callback connections."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile

from catalog.simcraft_queue.shared import Protocol, ok, require
from optpilot import simcraft
from optpilot.callback_adapter_runtime import CallbackAdapterHost

PROJECT = Path(__file__).resolve().parent / "simulation"


def run(root):
    store = root / "store"
    registration = simcraft.register_project(PROJECT, store, name="packing")
    resolved = registration["resolution"]

    def launch():
        return CallbackAdapterHost(store, registration["environment"], state_dir=root / "provider",
                                   coordinator_id="packing", deployment=resolved["configuration"], resolution=resolved)

    with simcraft.load_project(PROJECT) as model, closing(sqlite3.connect(root / "receipts.db")) as db:
        policies = model.POLICIES
        reference = simcraft.run(model, model.INITIAL, policies)
        events = list(model.INTERFACE["events"])
        assignments = {"select_lane": "scheduler", "assign_packers": "staffing"}
        revisions = {key: 0 for key in assignments}
        actions = []

        def handle(operation, target):
            owner = sessions[operation]
            assignment = assignments[operation]
            request = probe.request(owner)
            body = request["payload"]
            require(body["operation"] == operation, body)
            action = policies[operation](body["data"])
            probe.control(owner, assignment, revisions[operation], True)
            revisions[operation] += 1
            value = probe.reply(owner, assignment, revisions[operation], request, action)
            require(value["status"] == "succeeded" and value["result"] == action, value)
            actions.append({"connection": assignment, "operation": operation, "action": action})
            probe.control(owner, assignment, revisions[operation], False)
            revisions[operation] += 1
            params = {"connection_id": owner["connection_id"], "until": {"next_event": True}}
            boundary = probe.confirm(owner, "advance", params, "advance_boundary_pending")
            require(boundary["system_time"] == target, boundary)

        with launch() as host:
            probe = Protocol(host, db)
            creator = ok(probe.call("open", {"mode": "create", "config": {}, "initial": model.INITIAL,
                                             "events": events}))
            peer = ok(probe.call("open", {"mode": "connect", "config": {"system_id": creator["system_id"]},
                                          "initial": None, "events": events}))
            sessions = {"select_lane": creator, "assign_packers": peer}
            require(creator["system_id"] == peer["system_id"] and creator["connection_id"] != peer["connection_id"],
                    "Expected two connections to the same world")
            handle("select_lane", 10)
            # A stale control revision cannot answer the next operation.
            denied = probe.reply(creator, "scheduler", 1, probe.request(creator), 1)
            require(denied["status"] == "rejected" and denied["error"]["code"] == "reply_permission_revoked", denied)
            handle("assign_packers", 60)
            pending = probe.request(creator)
            # Restart at the pending third request. Keep the local receipt journal.
            host.process.stdin.close()
            require(host.process.wait(timeout=10) == 0, "Provider failed to exit")

        with launch() as resumed:
            probe.host = resumed
            require(resumed.provider_id == host.provider_id and pending == probe.request(creator),
                    "Restart lost the original decision")
            handle("select_lane", 70)
            handle("assign_packers", 120)
            for session in sessions.values():
                rows = probe.poll(session)["messages"]
                published = [m for m in rows if m["payload"]["type"] == "event"]
                actual = [{"event": m["payload"]["event"], "data": m["payload"]["data"]} for m in published]
                clocks = [m["system_time"] for m in published]
                require(actual == reference["events"] and clocks == [10, 60, 70, 120], published)
                requests = [m["payload"]["request_id"] for m in rows if m["payload"]["type"] == "operation_requested"]
                closed = [m["payload"]["request_id"] for m in rows if m["payload"]["type"] == "request_closed"]
                require(len(set(requests)) == 4 and requests == closed, "Requests must close exactly once")
            ok(probe.close(peer, "disconnect"))
            ok(probe.close(creator, "terminate"))
        return {"connections": len(sessions), "actions": actions, "event_times": clocks,
                "events": actual, "stale_reply": denied["error"]["code"], "restored_pending_at": pending["system_time"]}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="optpilot-packing-") as work:
        print(json.dumps(run(Path(work)), indent=2))
