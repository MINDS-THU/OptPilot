"""Four independent cells, a shared cell, relay loss and service restart."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import select
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from catalog.simcraft_dispatch.run import PROJECT
from catalog.simcraft_queue.shared import Protocol, ok, require
from optpilot.callback_adapter_runtime import CallbackAdapterHost
from optpilot.simcraft_service import register_service


@contextmanager
def factory(registration):
    process = subprocess.Popen(registration["service_command"], stdout=subprocess.PIPE, text=True)
    try:
        require(select.select([process.stdout], [], [], 15)[0] and process.stdout.readline().strip() == "ready",
                "Factory did not become ready")
        yield process
    finally:
        process.terminate()
        try:
            require(process.wait(timeout=10) == 0, "Factory did not stop cleanly")
        finally:
            process.stdout.close()


def exercise(root):
    store = root / "store"
    reg = register_service(PROJECT, store, root / "factory")
    fixed = reg["resolution"]

    def relay():
        return CallbackAdapterHost(store, reg["environment"], state_dir=root / "relay",
                                   coordinator_id="packing", deployment=fixed["configuration"], resolution=fixed)

    def create(index):
        config = {"mode": "create", "config": {}, "initial": {"express": 3, "regular": 4 + index},
                  "events": ["lane_ready", "packed"]}
        identity = probe.identity()
        session = ok(probe.call("open", config, identity))
        require(session == ok(probe.call("open", config, identity)), "Open retry created a second world")
        return session

    def clock(session):
        return probe.poll(session)["boundary"]["system_time"]

    def pending_advance(value):
        request = probe.request(owner)
        accepted = probe.reply(owner, "cell-0", 1, request, value)
        require(accepted["status"] == "succeeded", accepted)
        params = {"connection_id": owner["connection_id"], "until": {"next_event": True}}
        identity = probe.identity()
        first = probe.call("advance", params, identity)
        require(first["error"]["code"] == "advance_boundary_pending", first)
        return identity, params

    def recover(advance, expected):
        identity, params = advance
        # Commit the recovered prefix before confirming the same original advance.
        require(clock(owner) == expected, "Lost simulation clock")
        result = ok(probe.call("advance", params, identity))
        require(result["system_time"] == expected and result == ok(probe.call("advance", params, identity)),
                "A retried advance moved the clock twice")

    with closing(sqlite3.connect(root / "receipts.db")) as db:
        with factory(reg) as process:
            with relay() as host:
                original = host.provider_id
                probe = Protocol(host, db)
                cells = [create(i) for i in range(4)]
                require(len({s["system_id"] for s in cells}) == 4, "Systems must be distinct")
                owner = cells[0]
                for i, cell in enumerate(cells):
                    probe.control(cell, f"cell-{i}", 0, True)
                foreign = probe.reply(owner, "cell-0", 1, probe.request(cells[1]), "regular")
                require(foreign["status"] == "rejected" and foreign["error"]["code"] == "request_closed", foreign)
                pending = pending_advance("regular")
            require(process.poll() is None, "Closing the relay must leave the factory running")
            with relay() as resumed:
                probe.host = resumed
                require(resumed.provider_id == original, "Wrong provider after reconnect")
                recover(pending, 10)
                pending = pending_advance(2)
        # Even the simulation service can restart during an unconfirmed advance.
        with factory(reg), relay() as resumed:
            probe.host = resumed
            require(resumed.provider_id == original, "Wrong provider after factory restart")
            recover(pending, 60)
            peer = ok(probe.call("open", {"mode": "connect", "config": {"system_id": owner["system_id"]},
                                         "initial": None, "events": ["lane_ready", "packed"]}))
            require(clock(peer) == clock(owner) == 60, "Connect reset the system")
            require(probe.close(peer, "terminate")["error"]["code"] == "termination_not_owned", peer)
            probe.control(owner, "cell-0", 1, False)
            stale = probe.reply(owner, "cell-0", 1, probe.request(owner), "express")
            require(stale["error"]["code"] == "reply_permission_revoked", stale)
            probe.control(peer, "peer", 0, True)
            probe.tick(peer, "peer", 1, "express", 70)
            probe.control(peer, "peer", 1, False)
            ok(probe.close(peer, "disconnect"))
            probe.control(owner, "cell-0", 2, True)
            probe.tick(owner, "cell-0", 3, 2, 120)
            probe.control(owner, "cell-0", 3, False)

            for i, cell in enumerate(cells[1:], 1):
                for value, at in [("regular", 10), (1, 60), ("express", 70)][:i]:
                    probe.tick(cell, f"cell-{i}", 1, value, at)
                probe.control(cell, f"cell-{i}", 1, False)
                staged = next(m["payload"] for m in probe.poll(cell)["messages"] if m["payload"]["type"] == "event")
                require(staged["data"]["waiting"] == 4 + i, "Another world's backlog was used")
            clocks = [clock(cell) for cell in cells]
            require(clocks == [120, 10, 60, 70], clocks)
            events = [m for m in probe.poll(owner)["messages"] if m["payload"]["type"] == "event"]
            require([m["system_time"] for m in events] == [10, 60, 70, 120], events)
            for cell in cells:
                require(ok(probe.close(cell, "terminate"))["terminated"], cell)
            reset = create(0)
            reset_clock = clock(reset)
            require(reset_clock == 0 and reset["system_id"] not in {s["system_id"] for s in cells},
                    "A fresh run requires a new system identity")
            ok(probe.close(reset, "terminate"))
            return {"systems": 4, "clocks": clocks, "connected_at": 60, "relay_recovery": 10,
                    "service_recovery": 60, "events": len(events), "reset_clock": reset_clock,
                    "wrong_system": foreign["error"]["code"], "old_control": stale["error"]["code"]}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="optpilot-factory-", dir="/tmp") as directory:
        print(json.dumps(exercise(Path(directory)), indent=2))
