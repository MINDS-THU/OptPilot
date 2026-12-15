"""Verify SimCraft shared connections at the live Callback Adapter protocol."""

import json
from pathlib import Path
import select
import sqlite3
import tempfile
import time

from optpilot.callback_adapter_runtime import CallbackAdapterHost
from optpilot.sdk.protocol import decode_json, encode_json


TRACE = [
    {"completed": 1, "backlog": 5, "waiting": 5},
    {"completed": 3, "backlog": 3, "waiting": 8},
    {"completed": 4, "backlog": 2, "waiting": 10},
    {"completed": 6, "backlog": 0, "waiting": 10},
]
EVENTS = ["queue_tick"]


def require(condition, detail):
    if not condition:
        raise RuntimeError(f"Shared queue verification failed. {detail}")


def ok(reply):
    require(reply["outcome"] == "ok", reply)
    return reply["value"]


class Protocol:
    def __init__(self, host, receipt_db):
        self.host = host
        self.receipt_db = receipt_db
        self.next_id = 0
        self.call_sequences = {}
        self.receipt_db.execute("""CREATE TABLE IF NOT EXISTS observed (
            position INTEGER PRIMARY KEY, message_id TEXT NOT NULL UNIQUE,
            connection_id TEXT NOT NULL, envelope BLOB NOT NULL)""")

    def identity(self):
        self.next_id += 1
        return f"shared-queue:{self.next_id}"

    def call(self, method, params, identity=None):
        request = {"id": identity or self.identity(), "method": method, "params": params}
        stdin, stdout = self.host.process.stdin, self.host.process.stdout
        stdin.write(encode_json(request) + b"\n")
        require(select.select([stdout], [], [], 10)[0], f"The Callback host did not reply to {method}.")
        line = stdout.readline(1024 * 1024)
        require(line.endswith(b"\n"), f"The Callback host returned no complete reply to {method}.")
        reply = decode_json(line)
        require(reply["id"] == request["id"], f"The Callback host replied under a different {method} identity.")
        return reply

    def poll(self, session, *, acknowledge=True):
        connection = session["connection_id"]
        value = ok(self.call("poll", {"connection_id": connection, "after": None, "limit": 100}))
        require(not value["gap"] and len(value["messages"]) < 100, "Expected the complete fixed queue history in one page.")
        if not acknowledge:
            return value
        positions = []
        # Commit the returned envelopes to this standalone verifier's receipt
        # journal before returning their positions to the outbox owner.
        with self.receipt_db as db:
            for envelope in value["messages"]:
                saved = db.execute("SELECT position,connection_id,envelope FROM observed WHERE message_id=?",
                                   (envelope["message_id"],)).fetchone()
                encoded = encode_json(envelope)
                if saved is None:
                    position = db.execute("INSERT INTO observed(message_id,connection_id,envelope) VALUES (?,?,?)",
                                          (envelope["message_id"], connection, encoded)).lastrowid
                else:
                    position, original_connection, original_envelope = saved
                    require((original_connection, original_envelope) == (connection, encoded),
                            "The Callback host changed an already observed envelope.")
                positions.append({**{key: envelope[key] for key in ("message_id", "sender_id", "sequence")},
                                  "position": position})
            end = db.execute("SELECT COALESCE(MAX(position),0) FROM observed").fetchone()[0]
        receipt = {"receipt_id": self.identity(), "provider_id": self.host.provider_id, "system_id": session["system_id"],
                   "connection_id": connection, "cursor": value["cursor"], "messages": positions,
                   "boundary": {"position": end, "wall_time": time.time(), "system_time": None}}
        require(self.host.acknowledge(receipt) == receipt, "The Callback host did not confirm the original prefix.")
        return value

    def confirm(self, session, method, params, pending_code):
        identity = self.identity()
        first = self.call(method, params, identity)
        require(first["outcome"] == "unconfirmed" and first["error"]["code"] == pending_code, first)
        self.poll(session)
        return ok(self.call(method, params, identity))

    def control(self, session, assignment, previous_revision, active):
        params = {"connection_id": session["connection_id"], "assignment_id": assignment,
                  "active": active, "expected_revision": previous_revision, "control": None}
        value = self.confirm(session, "set_access", params, "control_boundary_pending")
        require(value["revision"] == previous_revision + 1 and value["active"] == active, value)

    def request(self, session):
        return [message for message in self.poll(session)["messages"] if message["payload"]["type"] == "operation_requested"][-1]

    def reply(self, session, assignment, revision, request, arguments):
        identity = self.identity()
        sequence = self.call_sequences.get(assignment, 0) + 1
        self.call_sequences[assignment] = sequence
        message = {"message_id": identity, "sender_id": "verifier:" + assignment, "sequence": sequence,
                   "system_id": session["system_id"], "system_time": None, "payload": {
                       "type": "call", "call_id": identity, "operation": request["payload"]["operation"], "arguments": arguments,
                       "request_id": request["payload"]["request_id"]}}
        params = {"connection_id": session["connection_id"], "assignment_id": assignment, "revision": revision, "message": message}
        value = ok(self.call("submit_call", params, identity))
        require(ok(self.call("submit_call", params, identity)) == value, "Replaying the original call changed the accepted result.")
        return value

    def tick(self, session, assignment, revision, capacity, expected_time):
        reply = self.reply(session, assignment, revision, self.request(session), capacity)
        require(reply["status"] == "succeeded" and reply["result"] == capacity, reply)
        params = {"connection_id": session["connection_id"], "until": {"next_event": True}}
        boundary = self.confirm(session, "advance", params, "advance_boundary_pending")
        require(boundary["system_time"] == expected_time, boundary)
        return reply["result"]

    def close(self, session, action):
        return self.call("close", {"connection_id": session["connection_id"], "action": action})


def stream(probe, session, expected):
    history = probe.poll(session, acknowledge=False)["messages"]
    events = [row for row in history if row["payload"]["type"] == "event"]
    actual = [(row["system_time"], row["payload"]["event"], row["payload"]["data"]) for row in events]
    require(actual == [(number, "queue_tick", value) for number, value in enumerate(expected, 1)],
            "The connection has the wrong tick history.")
    requested = [row["payload"]["request_id"] for row in history if row["payload"]["type"] == "operation_requested"]
    closures = [(row["payload"]["request_id"], row["payload"]["reason"]) for row in history
                if row["payload"]["type"] == "request_closed"]
    require(len(set(requested)) == len(requested)
            and closures == [(request, "answered") for request in requested[:len(expected)]],
            "The connection has the wrong request-closure history.")
    return events


def verify_shared(root, register_interactive, initial):
    work = Path(tempfile.mkdtemp(prefix="shared-queue-", dir=root))
    registration = register_interactive(root, store=work / "definitions")
    store = work / "definitions"
    environment, resolved = registration["environment"], registration["resolution"]
    receipt_db = sqlite3.connect(work / "receipts.sqlite3")
    try:
        with CallbackAdapterHost(store, environment, state_dir=work / "adapter", deployment=resolved["configuration"],
                                 coordinator_id="simcraft-shared", resolution=resolved) as host:
            probe = Protocol(host, receipt_db)
            creator = ok(probe.call("open", {"mode": "create", "config": {}, "initial": initial, "events": EVENTS}))
            peer = ok(probe.call("open", {"mode": "connect", "config": {"system_id": creator["system_id"]},
                                         "initial": None, "events": EVENTS}))
            require(creator["system_id"] == peer["system_id"] and creator["connection_id"] != peer["connection_id"],
                    "Create and connect must retain one system with distinct connections.")
            first_request, peer_request = probe.request(creator), probe.request(peer)
            require(first_request["sender_id"] != peer_request["sender_id"]
                    and first_request["payload"]["request_id"] != peer_request["payload"]["request_id"],
                    "The original pending request must use separate stream identities.")
            blocked = probe.close(creator, "terminate")
            require(blocked["outcome"] == "unconfirmed" and blocked["error"]["code"] == "shared_connections_active", blocked)
            forbidden = probe.close(peer, "terminate")
            require(forbidden["outcome"] == "unsupported" and forbidden["error"]["code"] == "termination_not_owned", forbidden)
            probe.control(creator, "creator", 0, True)
            capacities = [probe.tick(creator, "creator", 1, 1, 1), probe.tick(creator, "creator", 1, 2, 2)]
            probe.control(creator, "creator", 1, False)
            rejected = probe.reply(creator, "creator", 1, probe.request(creator), 2)
            require(rejected["status"] == "rejected" and rejected["error"]["code"] == "reply_permission_revoked", rejected)
            probe.control(peer, "peer", 0, True)
            capacities.append(probe.tick(peer, "peer", 1, 1, 3))
            probe.control(peer, "peer", 1, False)
            require(ok(probe.close(peer, "disconnect")) == {"disconnected": True, "terminated": False},
                    "The connected peer must disconnect independently.")
            probe.control(creator, "creator", 2, True)
            capacities.append(probe.tick(creator, "creator", 3, 2, 4))
            probe.control(creator, "creator", 3, False)
            creator_events = stream(probe, creator, TRACE)
            peer_events = stream(probe, peer, TRACE[:3])
            require(ok(probe.close(creator, "terminate")) == {"disconnected": True, "terminated": True},
                    "The creator must terminate the original model after the peer disconnects.")
            sources = []
            for session, events in ((creator, creator_events), (peer, peer_events)):
                messages = host.source_metadata(session["connection_id"], [event["message_id"] for event in events])["messages"]
                sources.append([message["source"] for message in messages])
            require(sources[0][:3] == sources[1] and all(sources[1]) and all(
                first["message_id"] != second["message_id"] for first, second in zip(creator_events, peer_events)),
                "Each stream copy must identify the same original native event.")
            host.process.stdin.close()
            require(host.process.wait(timeout=10) == 0, "The Callback host did not exit cleanly.")
    finally:
        receipt_db.close()
    result = {"status": "passed", "system_id": creator["system_id"], "provider_id": host.provider_id,
              "connections": {"creator": creator["connection_id"], "peer": peer["connection_id"]}, "capacities": capacities,
              "shared_event_sources": [source["source_id"] for source in sources[1]],
              "event_times": {"creator": [row["system_time"] for row in creator_events],
                              "peer": [row["system_time"] for row in peer_events]},
              "result": TRACE[-1], "evidence_directory": str(work)}
    (work / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result
