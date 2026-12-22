"""Actual callback model effects, durable controls, outbox and process-loss retry."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from uuid import uuid4

from interactive_job_shop_fixture import INITIAL, INITIALIZATION_SCHEMA, INTERFACE, model_class
from optpilot._callback_receipts import (ACKNOWLEDGE_V2_MAX_BYTES, ACKNOWLEDGE_V2_MAX_MESSAGES,
                                        initial_prefix_digest, next_prefix_digest)
from optpilot._content_identity import request_digest
from optpilot._database_migrations import open_database
from optpilot.sdk._callback_store import _SCHEMA, decode
from optpilot.sdk.callback_adapter import CallbackAdapter


class ObservationOnlyAdapterTest(unittest.TestCase):
    def adapter(self, directory, interface):
        class Sensor:
            def initialize(self, initial, emit):
                for name in ("sample", "impact"):
                    emit({"type": "event", "event": name, "data": 1})
                return {"now": 0}

            def system_time(self, state):
                return state["now"]

        return CallbackAdapter(directory, deployment={}, coordinator_id="observer", interface=interface,
                               initialization_schema={"type": "null"}, config={}, model=Sensor())

    def test_event_only_subscription_does_not_need_a_controller(self):
        events = {name: {"schema": {"type": "integer"}} for name in ("sample", "impact")}
        with tempfile.TemporaryDirectory() as directory:
            adapter = self.adapter(Path(directory), {"operations": {}, "events": events})
            opened = adapter.dispatcher.dispatch({"id": "start", "method": "open", "params": {
                "mode": "create", "config": {}, "initial": None, "events": ["sample"]}})
            self.assertEqual(opened["outcome"], "ok", opened)
            polled = adapter.dispatcher.dispatch({"id": "read", "method": "poll", "params": {
                "connection_id": opened["value"]["connection_id"], "after": None, "limit": 10}})
            self.assertEqual(polled["outcome"], "ok", polled)
            self.assertEqual([message["payload"] for message in polled["value"]["messages"]],
                             [{"type": "event", "event": "sample", "data": 1}])

    def test_require_both_maps_and_at_least_one_operation_or_event_before_startup(self):
        invalid = ({"operations": {}, "events": {}}, {"events": INTERFACE["events"]},
                   {"operations": INTERFACE["operations"]}, {"operations": [], "events": INTERFACE["events"]},
                   {"operations": INTERFACE["operations"], "events": []})
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "provider"
            for interface in invalid:
                with self.subTest(interface=interface), self.assertRaisesRegex(ValueError, "EnvironmentInterface"):
                    self.adapter(state, interface)
                self.assertFalse(state.exists())


class CallbackAdapterTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.counter = 0
        self.positions = {}
        self.reopen()
        self.session = self.call("open", {"mode": "create", "config": {}, "initial": deepcopy(INITIAL),
                                          "events": ["temperature", "job_completed"]}, "open")["value"]
        self.connection = self.session["connection_id"]
        self.control(True, 0, "grant")

    def reopen(self):
        self.adapter = CallbackAdapter(self.path, deployment={"model": "frozen-fixture"}, coordinator_id="coordinator",
            interface=INTERFACE, initialization_schema=INITIALIZATION_SCHEMA, config={}, model=model_class()())

    def call(self, method, params, identity=None):
        self.counter += 1
        return self.adapter.dispatcher.dispatch({"id": identity or "method-" + str(self.counter), "method": method, "params": params})

    def poll(self, *, after=None, limit=1000, connection=None):
        return self.call("poll", {"connection_id": connection or self.connection, "after": after, "limit": limit})["value"]

    def ack(self, polled=None, *, connection=None):
        connection = connection or self.connection
        polled = self.poll(connection=connection) if polled is None else polled
        messages = self.adapter.outbox_prefix(connection, cursor=polled["cursor"])
        for message in messages:
            self.positions.setdefault(message["message_id"], len(self.positions) + 1)
        receipt = {"receipt_id": "receipt-" + uuid4().hex, "provider_id": self.adapter.provider_id,
            "system_id": self.session["system_id"], "connection_id": connection, "cursor": polled["cursor"],
            "boundary": {"position": len(self.positions), "wall_time": time.time(), "system_time": None},
            "messages": [{**{key: item[key] for key in ("message_id", "sender_id", "sequence")},
                          "position": self.positions[item["message_id"]]} for item in messages]}
        self.assertEqual(self.adapter.acknowledge(receipt), receipt)
        return receipt

    def compact_receipt(self, *, previous=None, limit=100):
        start = 0 if previous is None else previous["end_offset"]
        after = self.adapter._cursor(self.connection, start)
        polled = self.poll(after=after, limit=limit)
        provider_id, system_id = self.adapter.provider_id, self.session["system_id"]
        binding = request_digest({"provider_id": provider_id, "deployment": {"model": "frozen-fixture"}})
        base = (initial_prefix_digest(binding_digest=binding, coordinator_id="coordinator", system_id=system_id,
                    connection_id=self.connection) if previous is None else previous["prefix_digest"])
        prefix, messages = base, []
        for offset, envelope in enumerate(polled["messages"], start + 1):
            position = self.positions.setdefault(envelope["message_id"], len(self.positions) + 1)
            item = {**{key: envelope[key] for key in ("message_id", "sender_id", "sequence")},
                    "position": position, "envelope_digest": request_digest(envelope)}
            messages.append(item)
            prefix = next_prefix_digest(prefix, offset, item)
        return {"receipt_id": "receipt-" + uuid4().hex, "provider_id": provider_id,
                "system_id": system_id, "connection_id": self.connection, "cursor": polled["cursor"],
                "boundary": {"position": len(self.positions), "wall_time": time.time(), "system_time": None},
                "binding_digest": binding, "start_offset": start, "end_offset": start + len(messages),
                "base_digest": base, "prefix_digest": prefix, "messages": messages}

    def control(self, active, expected, identity):
        params = {"connection_id": self.connection, "assignment_id": "assignment", "expected_revision": expected,
                  "active": active, "control": None}
        self.assertEqual(self.call("set_access", params, identity)["outcome"], "unconfirmed")
        self.ack()
        response = self.call("set_access", params, identity)
        self.assertEqual(response["outcome"], "ok", response)
        return response

    def advance(self, identity, until=None):
        params = {"connection_id": self.connection, "until": until or {"next_event": True}}
        first = self.call("advance", params, identity)
        self.assertEqual(first["outcome"], "unconfirmed", first)
        self.ack()
        result = self.call("advance", params, identity)
        self.assertEqual(result["outcome"], "ok", result)
        return result

    def submit(self, call_id, operation="dispatch", arguments=None, request_id=None, *, revision=1, identity=None):
        arguments = {"job": "J17", "machine": "M1"} if arguments is None else arguments
        payload = {"type": "call", "call_id": call_id, "operation": operation, "arguments": arguments}
        if request_id is not None:
            payload["request_id"] = request_id
        number = sum(ord(character) for character in call_id)
        envelope = {"message_id": "core:" + call_id, "sender_id": "core:" + call_id, "system_id": self.session["system_id"],
                    "sequence": number, "system_time": None, "payload": payload}
        return self.call("submit_call", {"connection_id": self.connection, "assignment_id": "assignment",
                         "revision": revision, "message": envelope}, identity or "submit:" + call_id)

    def inspect(self, call_id):
        return self.call("inspect_call", {"connection_id": self.connection, "call_id": call_id})["value"]

    def test_interleaved_requests_events_proactive_call_and_actual_results(self):
        self.assertEqual(self.session["clock_mode"], "external")
        self.advance("arrivals")
        bodies = [item["payload"] for item in self.poll()["messages"]]
        self.assertEqual([item["type"] for item in bodies], ["event", "operation_requested", "event", "operation_requested"])
        self.assertEqual([item["data"]["job"] for item in bodies if item["type"] == "operation_requested"], ["J17", "J18"])
        self.assertEqual(self.submit("long", request_id="dispatch:J17")["value"]["status"], "running")
        self.assertEqual(self.submit("fast", arguments={"job": "J18", "machine": "M2"}, request_id="dispatch:J18")["value"]["status"], "running")
        self.assertEqual(self.submit("speed", "set_speed", {"machine": "M1", "speed": 2})["value"]["result"]["speed"], 2)
        self.assertEqual(self.inspect("long")["status"], "running")
        self.advance("complete-fast")
        self.assertEqual(self.inspect("fast")["result"]["duration"], INITIAL["jobs"][1]["work"]["M2"])
        self.assertEqual(self.inspect("long")["status"], "running")
        self.advance("complete-long")
        self.assertEqual(self.inspect("long")["result"]["duration"], INITIAL["jobs"][0]["work"]["M1"] / 2)
        # The original method terminal response stays running after native completion.
        self.assertEqual(self.submit("long", request_id="dispatch:J17")["value"]["status"], "running")
        completed = [item for item in self.poll()["messages"] if item["payload"].get("event") == "job_completed"]
        self.assertEqual([item["system_time"] for item in completed], [3, 4])

    def test_seconds_advance_preserves_each_event_actual_clock(self):
        self.advance("arrivals")
        self.submit("one", request_id="dispatch:J17")
        self.submit("two", arguments={"job": "J18", "machine": "M2"}, request_id="dispatch:J18")
        self.advance("long-step", {"seconds": 20})
        completed = [item for item in self.poll()["messages"] if item["payload"].get("event") == "job_completed"]
        self.assertEqual([item["system_time"] for item in completed], [3, 8])
        self.assertEqual(self.poll()["boundary"]["system_time"], 20)

    def test_arbitrary_ids_cannot_alias_callback_and_call_status_emissions(self):
        self.advance("arrivals")
        self.submit("x:callback:0", request_id="dispatch:J17")
        self.advance("tick")
        self.assertEqual(self.inspect("x:callback:0")["status"], "succeeded")
        original = self.adapter.model.advance

        def event(state, until, emit):
            result = original(state, until, emit)
            state["temperature"] += 1
            emit({"type": "event", "event": "temperature", "data": {"value": state["temperature"]}})
            return result

        self.adapter.model.advance = event
        self.advance("tick:status:x")
        messages = self.poll()["messages"]
        self.assertEqual(messages[-1]["payload"], {"type": "event", "event": "temperature", "data": {"value": 23}})
        provider = [item for item in messages if item["sender_id"] == self.adapter.session_metadata(self.connection)["sender_id"]]
        self.assertEqual([item["sequence"] for item in provider], list(range(1, len(provider) + 1)))
        self.assertEqual(len({item["message_id"] for item in messages}), len(messages))

    def test_duplicate_emission_content_conflict_cannot_silently_drop_new_message(self):
        self.advance("arrivals")
        with self.adapter.store.database() as db:
            row = db.execute("SELECT emission_key,envelope FROM outbox LIMIT 1").fetchone()
        import json
        original = json.loads(row["envelope"])
        with self.adapter.store.database(write=True) as db:
            self.assertEqual(self.adapter._emit(db, self.connection, row["emission_key"], envelope=original), original)
            with self.assertRaisesRegex(ValueError, "Emission identity"):
                self.adapter._emit(db, self.connection, row["emission_key"], envelope={**original, "message_id": "different"})

    def test_wrong_job_rejected_without_closing_request_and_fixed_call_conflicts(self):
        self.advance("arrivals")
        rejected = self.submit("bad", arguments={"job": "J18", "machine": "M1"}, request_id="dispatch:J17")
        self.assertEqual(rejected["value"]["status"], "rejected")
        good = self.submit("good", request_id="dispatch:J17")
        self.assertEqual(good["value"]["status"], "running")
        conflict = self.submit("good", arguments={"job": "J17", "machine": "M2"}, request_id="dispatch:J17", identity="changed")
        self.assertEqual(conflict["outcome"], "rejected")
        self.assertEqual(conflict["error"]["code"], "identity_conflict")
        closed = [item for item in self.poll()["messages"] if item["payload"]["type"] == "request_closed"]
        self.assertEqual(len(closed), 1)

    def test_revoke_blocks_new_call_and_exact_accepted_call_replays(self):
        self.advance("arrivals")
        original = self.submit("accepted", request_id="dispatch:J17")
        self.control(False, 1, "revoke")
        self.assertEqual(self.submit("accepted", request_id="dispatch:J17"), original)
        denied = self.submit("new", arguments={"job": "J18", "machine": "M2"}, request_id="dispatch:J18")
        self.assertEqual(denied["value"]["error"]["code"], "reply_permission_revoked")
        self.assertEqual(self.inspect("accepted")["status"], "running")

    def test_pending_advance_survives_reopen_without_duplicate_requests(self):
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        original = self.poll()["messages"]
        provider = self.adapter.provider_id
        self.reopen()
        self.assertEqual(self.adapter.provider_id, provider)
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        self.assertEqual(self.poll()["messages"], original)
        self.ack()
        first = self.call("advance", params, "arrivals")
        self.assertEqual(first["outcome"], "ok")
        self.assertEqual(self.call("advance", params, "arrivals"), first)

    def test_partial_poll_and_later_effect_preserve_original_advance_prefix(self):
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", params, "step")["outcome"], "unconfirmed")
        original_submit = self.adapter.model.submit

        def submit_later(state, *args):
            state["now"] = 1
            return original_submit(state, *args)

        # The later operation changes the live model and adds outbox records
        # while the original advance is still awaiting its Core receipt.
        self.adapter.model.submit = submit_later
        self.assertEqual(self.submit("speed-later", "set_speed", {"machine": "M1", "speed": 2})["value"]["status"],
                         "succeeded")
        first = self.poll(limit=2)
        self.assertEqual(len(first["messages"]), 2)
        self.assertIsNone(first["boundary"]["system_time"])
        self.ack(first)
        self.assertEqual(self.call("advance", params, "step")["outcome"], "unconfirmed")

        self.reopen()
        exact = self.poll(after=first["cursor"])
        self.assertEqual([message["payload"]["type"] for message in exact["messages"]], ["event", "operation_requested"])
        self.assertEqual(exact["boundary"]["system_time"], 0)
        receipt = self.ack(exact)
        confirmed = self.call("advance", params, "step")
        self.assertEqual(confirmed["value"], {**receipt["boundary"], "system_time": 0})
        later = self.poll(after=exact["cursor"])
        self.assertEqual([message["payload"]["type"] for message in later["messages"]],
                         ["call", "call_status", "call_result"])
        self.assertEqual(later["boundary"]["system_time"], 1)
        self.ack(later)
        self.assertEqual(self.call("advance", params, "step"), confirmed)

    def test_regular_poll_reports_clock_only_at_its_outbox_end(self):
        self.advance("arrivals")
        first = self.poll(limit=1)
        self.assertIsNone(first["boundary"]["system_time"])
        last = self.poll(after=first["cursor"])
        self.assertEqual(last["boundary"]["system_time"], 0)

    def test_shared_pending_advance_uses_each_connections_original_prefix(self):
        peer = self.call("open", {"mode": "connect", "config": {"system_id": self.session["system_id"]},
            "initial": None, "events": ["temperature", "job_completed"]})["value"]["connection_id"]
        self.submit("before-advance", "set_speed", {"machine": "M1", "speed": 2})
        step = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", step, "shared-step")["outcome"], "unconfirmed")
        self.submit("after-advance", "set_speed", {"machine": "M1", "speed": 3})
        left, right = self.poll(), self.poll(connection=peer)
        self.assertEqual(len(left["messages"]), 7)
        self.assertEqual(len(right["messages"]), 4)
        self.assertEqual(right["boundary"]["system_time"], 0)
        self.ack(right, connection=peer)
        self.assertEqual(self.call("advance", step, "shared-step")["outcome"], "unconfirmed")
        self.reopen()
        self.assertEqual(self.poll(connection=peer)["messages"], right["messages"])
        self.ack(left)
        self.assertEqual(self.call("advance", step, "shared-step")["outcome"], "ok")
        later = self.poll(after=left["cursor"])["messages"]
        self.assertEqual([item["payload"]["type"] for item in later], ["call", "call_status", "call_result"])
        self.assertEqual(self.poll(connection=peer, after=right["cursor"])["messages"], [])

    def test_native_request_names_cannot_collide_with_another_stream_alias(self):
        self.advance("arrivals")
        peer = self.call("open", {"mode": "connect", "config": {"system_id": self.session["system_id"]},
            "initial": None, "events": ["temperature", "job_completed"]})["value"]["connection_id"]
        collision = self.poll(connection=peer)["messages"][1]["payload"]["request_id"]
        original = self.adapter.model.advance
        def extra_request(state, until, emit):
            result = original(state, until, emit)
            emit({"type": "operation_requested", "operation": "dispatch", "request_id": collision,
                  "data": {"job": "J17", "private": "collision"}})
            return result
        self.adapter.model.advance = extra_request
        self.advance("new-native-name")
        aliases = []
        for connection in (self.connection, peer):
            messages = [item for item in self.poll(connection=connection)["messages"]
                        if item["payload"]["type"] == "operation_requested"]
            aliases.extend(item["payload"]["request_id"] for item in messages)
            source = self.adapter.source_metadata(connection, [messages[-1]["message_id"]])["messages"][0]["source"]
            self.assertEqual(source["payload"]["request_id"], collision)
        self.assertEqual(len(set(aliases)), 6)

    def test_invalid_callback_rolls_back_model_state_requests_and_outbox(self):
        original = self.adapter.model.advance
        def invalid(state, until, emit):
            result = original(state, until, emit)
            emit({"type": "operation_requested", "operation": "dispatch", "request_id": "dispatch:J17",
                  "data": {"job": "J17", "private": "duplicate"}})
            return result
        self.adapter.model.advance = invalid
        result = self.call("advance", {"connection_id": self.connection, "until": {"next_event": True}}, "invalid")
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(self.poll()["messages"], [])
        self.adapter.model.advance = original
        self.advance("valid")
        self.assertEqual(sum(item["payload"]["type"] == "operation_requested" for item in self.poll()["messages"]), 2)

    @unittest.skipUnless(hasattr(os, "fork"), "Crash test uses process exit")
    def test_actual_process_exit_after_call_commit_recovers_original_effect(self):
        self.advance("arrivals")
        child = os.fork()
        if child == 0:
            original = self.adapter._submit_call
            def crash(*args):
                original(*args)
                os._exit(84)
            self.adapter._submit_call = crash
            self.submit("once", request_id="dispatch:J17")
            os._exit(99)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 84)
        self.reopen()
        result = self.submit("once", request_id="dispatch:J17")
        self.assertEqual(result["value"]["status"], "running")
        bodies = [item["payload"] for item in self.poll()["messages"]]
        self.assertEqual(sum(item["type"] == "call" for item in bodies), 1)
        self.assertEqual(sum(item["type"] == "request_closed" for item in bodies), 1)
        self.advance("finish")
        self.assertEqual(self.inspect("once")["result"]["duration"], INITIAL["jobs"][0]["work"]["M1"])

    @unittest.skipUnless(hasattr(os, "fork"), "Crash test uses process exit")
    def test_actual_exit_after_advance_commit_does_not_reemit_arrivals(self):
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        child = os.fork()
        if child == 0:
            original = self.adapter._advance
            def crash(*args):
                original(*args)
                os._exit(85)
            self.adapter._advance = crash
            self.call("advance", params, "arrivals")
            os._exit(99)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 85)
        self.reopen()
        before = self.poll()["messages"]
        self.assertEqual(len(before), 4)
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        self.assertEqual(self.poll()["messages"], before)
        self.ack()
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "ok")

    def test_parallel_duplicate_call_has_one_acceptance_and_closure(self):
        self.advance("arrivals")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.submit("once", request_id="dispatch:J17"), range(4)))
        self.assertTrue(all(item == results[0] for item in results))
        self.assertEqual(sum(item["payload"]["type"] == "request_closed" for item in self.poll()["messages"]), 1)

    def test_shared_native_requests_use_stream_aliases_and_accept_only_one_reply(self):
        self.advance("arrivals")
        peer = self.call("open", {"mode": "connect", "config": {"system_id": self.session["system_id"]},
            "initial": None, "events": ["temperature", "job_completed"]})["value"]["connection_id"]
        creator_messages, peer_messages = self.poll()["messages"], self.poll(connection=peer)["messages"]
        self.assertNotEqual(self.adapter.session_metadata(peer)["sender_id"],
                            self.adapter.session_metadata(self.connection)["sender_id"])
        self.assertEqual([item["sequence"] for item in peer_messages], [1, 2, 3, 4])
        peer_request = peer_messages[1]["payload"]["request_id"]
        self.assertNotEqual(peer_request, "dispatch:J17")
        source = self.adapter.source_metadata(self.connection, [creator_messages[1]["message_id"]])["messages"][0]["source"]
        self.assertEqual(source, self.adapter.source_metadata(peer, [peer_messages[1]["message_id"]])["messages"][0]["source"])
        with self.assertRaises(ValueError):
            self.adapter.source_metadata(peer, [creator_messages[1]["message_id"]])
        grant = {"connection_id": peer, "assignment_id": "peer-assignment", "expected_revision": 0,
                 "active": True, "control": None}
        self.assertEqual(self.call("set_access", grant, "peer-grant")["outcome"], "unconfirmed")
        self.ack(connection=peer)
        self.assertEqual(self.call("set_access", grant, "peer-grant")["outcome"], "ok")
        def peer_submit(identity, request_id, arguments=None):
            return self.call("submit_call", {"connection_id": peer, "assignment_id": "peer-assignment", "revision": 1,
                "message": {"message_id": identity, "sender_id": "peer-core:" + identity, "system_id": self.session["system_id"],
                    "sequence": 1, "system_time": None, "payload": {"type": "call", "call_id": identity,
                        "operation": "dispatch", "request_id": request_id,
                        "arguments": arguments or {"job": "J17", "machine": "M1"}}}})
        self.assertEqual(peer_submit("foreign-request", "dispatch:J17")["value"]["error"]["code"], "request_closed")
        self.assertEqual(peer_submit("peer-job", peer_request)["value"]["status"], "running")
        self.assertEqual(self.submit("duplicate-job", request_id="dispatch:J17")["value"]["error"]["code"], "request_closed")
        self.advance("finish-peer-job")
        creator_messages, peer_messages = self.poll()["messages"], self.poll(connection=peer)["messages"]
        def call_id(message):
            payload = message["payload"]
            return payload.get("call_id") or payload.get("snapshot", {}).get("call_id")
        self.assertNotIn("peer-job", [call_id(item) for item in creator_messages])
        self.assertNotIn("duplicate-job", [call_id(item) for item in peer_messages])
        completed = [item for item in peer_messages if item["payload"].get("event") == "job_completed"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["payload"]["call_id"], "peer-job")
        for connection, identity in ((self.connection, "dispatch:J17"), (peer, peer_request)):
            closed = [item["payload"] for item in self.poll(connection=connection)["messages"]
                      if item["payload"]["type"] == "request_closed"]
            self.assertEqual(closed, [{"type": "request_closed", "request_id": identity, "reason": "answered"}])
        original_peer = self.poll(connection=peer)["messages"]
        self.reopen()
        self.assertEqual(self.poll(connection=peer)["messages"], original_peer)
        second_alias = peer_messages[3]["payload"]["request_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(self.submit, "racing-creator", arguments={"job": "J18", "machine": "M2"},
                               request_id="dispatch:J18")
            right = pool.submit(peer_submit, "racing-peer", second_alias, {"job": "J18", "machine": "M2"})
            outcomes = [left.result()["value"], right.result()["value"]]
        self.assertCountEqual([item["status"] for item in outcomes], ["running", "rejected"])
        self.assertEqual(next(item for item in outcomes if item["status"] == "rejected")["error"]["code"], "request_closed")
        for connection in (self.connection, peer):
            self.assertEqual(sum(item["payload"]["type"] == "request_closed"
                                 for item in self.poll(connection=connection)["messages"]), 2)

    def test_old_receipt_cannot_confirm_new_advance_even_with_same_cursor(self):
        old = self.ack()
        self.assertEqual(self.adapter.acknowledge(old), old)
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        self.adapter.acknowledge(old)
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        self.ack()
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "ok")

    def test_compact_receipt_repairs_lost_reply_and_only_new_empty_poll_confirms_transition(self):
        base = self.adapter.acknowledgement_status(self.connection)
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        first = self.compact_receipt(previous=base, limit=2)
        accepted = self.adapter.acknowledge_v2(first)
        self.assertEqual(accepted["request_digest"], request_digest(first))
        self.reopen()
        self.assertEqual(self.adapter.acknowledgement_status(self.connection), accepted)
        self.assertEqual(self.adapter.acknowledge_v2(first), accepted)
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        second = self.compact_receipt(previous=accepted)
        head = self.adapter.acknowledge_v2(second)
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "ok")
        params = {"connection_id": self.connection, "assignment_id": "assignment", "expected_revision": 1,
                  "active": False, "control": None}
        self.assertEqual(self.call("set_access", params, "revoke")["outcome"], "unconfirmed")
        self.assertEqual(self.adapter.acknowledge_v2(first), accepted)
        self.assertEqual(self.adapter.acknowledge_v2(second), head)
        self.assertEqual(self.call("set_access", params, "revoke")["outcome"], "unconfirmed")
        self.assertEqual(self.adapter.acknowledgement_status(self.connection), head)
        empty = self.compact_receipt(previous=head)
        self.assertEqual(empty["messages"], [])
        latest = self.adapter.acknowledge_v2(empty)
        self.assertEqual((latest["end_offset"], latest["prefix_digest"]), (head["end_offset"], head["prefix_digest"]))
        self.assertGreater(latest["generation"], head["generation"])
        self.assertEqual(self.call("set_access", params, "revoke")["outcome"], "ok")
        with self.adapter.store.database() as db:
            compact_rows = db.execute("SELECT value FROM receipts WHERE generation>? ORDER BY generation",
                                      (base["generation"],)).fetchall()
        self.assertEqual([row[0] for row in compact_rows], ["", "", ""])

    def test_compact_receipt_rejects_an_unverified_delta_without_advancing_the_head(self):
        base = self.adapter.acknowledgement_status(self.connection)
        params = {"connection_id": self.connection, "until": {"next_event": True}}
        self.assertEqual(self.call("advance", params, "arrivals")["outcome"], "unconfirmed")
        first = self.compact_receipt(previous=base, limit=2)
        broken_envelope = deepcopy(first["messages"])
        broken_envelope[1]["envelope_digest"] = "0" * 64
        duplicate_position = deepcopy(first["messages"])
        duplicate_position[1]["position"] = duplicate_position[0]["position"]
        oversized = {**first, "receipt_id": "x" * ACKNOWLEDGE_V2_MAX_BYTES}
        rejected = (
            {**first, "messages": first["messages"][:-1]},
            {**first, "messages": [{}] * (ACKNOWLEDGE_V2_MAX_MESSAGES + 1)},
            {**first, "messages": broken_envelope}, {**first, "messages": duplicate_position},
            {**first, "prefix_digest": "0" * 64}, {**first, "base_digest": "0" * 64},
            {**first, "binding_digest": "0" * 64}, {**first, "system_id": "other-system"}, oversized,
        )
        for candidate in rejected:
            with self.assertRaises(ValueError):
                self.adapter.acknowledge_v2(candidate)
            self.assertEqual(self.adapter.acknowledgement_status(self.connection), base)
        with self.adapter.store.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE record_position IS NOT NULL").fetchone()[0],
                             base["end_offset"])
        accepted = self.adapter.acknowledge_v2(first)
        for altered in ({**first, "receipt_id": "stale-base"},
                        {**first, "boundary": {**first["boundary"], "wall_time": time.time()}}):
            with self.assertRaises(ValueError):
                self.adapter.acknowledge_v2(altered)
        self.assertEqual(self.adapter.acknowledgement_status(self.connection), accepted)

    def test_cancel_and_termination_preserve_original_calls_and_close_requests(self):
        self.advance("arrivals")
        self.submit("one", request_id="dispatch:J17")
        result = self.call("cancel_call", {"connection_id": self.connection, "call_id": "one", "cancel_id": "cancel"})
        self.assertTrue(result["value"]["accepted"])
        self.assertEqual(self.inspect("one")["status"], "cancelled")
        closed = self.call("close", {"connection_id": self.connection, "action": "terminate"})
        self.assertEqual(closed["value"], {"disconnected": True, "terminated": True})
        withdrawal = [item["payload"] for item in self.poll()["messages"] if item["payload"]["type"] == "request_closed"]
        self.assertEqual([item["reason"] for item in withdrawal], ["answered", "withdrawn"])

    def test_populated_provider_schema_upgrade_preserves_original_links_and_prefix(self):
        self.advance("arrivals")
        self.assertEqual(self.submit("one", request_id="dispatch:J17")["value"]["status"], "running")
        old_schema = replace(_SCHEMA, migrations=_SCHEMA.migrations[:1])
        old_path = self.path / "old.sqlite3"
        baseline = {}
        tables = ("provider", "sessions", "controls", "control_changes", "calls", "cancellations",
                  "outbox", "receipts", "evidence", "models", "native_requests", "advances")
        with closing(open_database(old_path, old_schema)) as old, old, self.adapter.store.database() as current:
            for table in tables:
                # Private test tables come from the fixed ordered v1 schema above.
                names = ",".join(row["name"] for row in old.execute(f"PRAGMA table_info({table})"))
                rows = [tuple(row) for row in current.execute(f"SELECT {names} FROM {table} ORDER BY rowid")]
                placeholders = ",".join("?" for _ in names.split(","))
                old.executemany(f"INSERT INTO {table}({names}) VALUES({placeholders})", rows)
                baseline[table] = (names, rows)
        with closing(open_database(old_path, _SCHEMA)) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(upgraded.execute("PRAGMA foreign_key_check").fetchall(), [])
            for table, (names, rows) in baseline.items():
                self.assertEqual([tuple(row) for row in upgraded.execute(f"SELECT {names} FROM {table} ORDER BY rowid")], rows)
            self.assertIsNone(upgraded.execute("SELECT disconnect_offset FROM sessions").fetchone()[0])
            self.assertEqual(upgraded.execute("SELECT count(*) FROM callback_sources").fetchone()[0], 5)
            self.assertEqual(upgraded.execute("SELECT count(*) FROM request_aliases").fetchone()[0], 2)
        # Resume the upgraded provider with its original method journal. Old
        # request aliases and source messages remain usable by new connections.
        legacy = self.path / "legacy"
        legacy.mkdir()
        with closing(sqlite3.connect(old_path)) as source, closing(sqlite3.connect(legacy / "callback.sqlite3")) as target:
            source.backup(target)
        with closing(sqlite3.connect(self.path / "requests.sqlite3")) as source, closing(sqlite3.connect(legacy / "requests.sqlite3")) as target:
            source.backup(target)
        self.path = legacy
        self.reopen()
        legacy_receipt = decode(baseline["receipts"][1][-1][-1])
        status = self.adapter.acknowledgement_status(self.connection)
        self.assertEqual(status["receipt_id"], legacy_receipt["receipt_id"])
        self.assertEqual(status["request_digest"], request_digest(legacy_receipt))
        self.assertEqual(self.adapter.acknowledge(legacy_receipt), legacy_receipt)
        compact = self.compact_receipt(previous=status)
        self.assertGreater(compact["end_offset"], status["end_offset"])
        self.assertEqual(self.adapter.acknowledge_v2(compact)["end_offset"], compact["end_offset"])
        self.advance("upgraded-finish")
        self.assertEqual(self.inspect("one")["status"], "succeeded")
        peer = self.call("open", {"mode": "connect", "config": {"system_id": self.session["system_id"]},
            "initial": None, "events": ["temperature", "job_completed"]})["value"]["connection_id"]
        peer_messages = self.poll(connection=peer)["messages"]
        self.assertEqual([item["payload"]["type"] for item in peer_messages],
                         ["event", "operation_requested", "event", "operation_requested", "request_closed"])
        sources = self.adapter.source_metadata(peer, [item["message_id"] for item in peer_messages])
        self.assertEqual(sources["messages"][1]["source"]["payload"]["request_id"], "dispatch:J17")

    def test_received_cancel_does_not_claim_unconfirmed_native_termination(self):
        self.advance("arrivals")
        self.submit("one", request_id="dispatch:J17")
        self.adapter.model.cancel = lambda state, call_id, emit: {"call_id": call_id, "status": "running",
            "uncertainty": False, "uncertain_about": [], "result_status": "pending"}
        result = self.call("close", {"connection_id": self.connection, "action": "terminate"})
        self.assertEqual(result["outcome"], "unconfirmed")
        self.assertFalse(result["value"]["terminated"])
        self.assertEqual(self.inspect("one")["status"], "running")

    def test_legacy_shared_sender_cannot_silently_change_historical_ownership(self):
        peer = self.call("open", {"mode": "connect", "config": {"system_id": self.session["system_id"]},
            "initial": None, "events": ["temperature", "job_completed"]})["value"]["connection_id"]
        sender = self.adapter.session_metadata(self.connection)["sender_id"]
        with self.adapter.store.database(write=True) as db:
            db.execute("UPDATE sessions SET sender_id=? WHERE connection_id=?", (sender, peer))
        with self.assertRaisesRegex(ValueError, "Legacy shared senders"):
            self.reopen()

    def test_cached_cancel_requires_original_connection_for_new_method(self):
        self.advance("arrivals")
        self.submit("one", request_id="dispatch:J17")
        params = {"connection_id": self.connection, "call_id": "one", "cancel_id": "cancel"}
        original = self.call("cancel_call", params, "original-cancel")
        self.assertEqual(original["outcome"], "ok")
        bad = {**params, "connection_id": "unknown-connection"}
        self.assertEqual(self.call("cancel_call", bad, "wrong-connection")["outcome"], "rejected")
        self.assertEqual(self.call("cancel_call", params, "original-cancel"), original)
        self.assertEqual(self.call("cancel_call", params, "new-cancel")["value"], original["value"])
