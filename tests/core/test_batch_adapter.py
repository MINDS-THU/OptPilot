"""Durable batch-provider calls, control cuts and actual process-loss recovery."""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from optpilot.sdk.batch_adapter import BatchAdapter, BatchConflict
from optpilot.sdk._batch_store import decode


def snapshot(call_id, status="running", *, result_status="pending", result=0, uncertain=False):
    value = {"call_id": call_id, "status": status, "uncertainty": uncertain,
             "uncertain_about": ["execution"] if uncertain else [], "result_status": result_status}
    if result_status == "available":
        value["result"] = result
    if status in ("rejected", "failed"):
        value["error"] = {"code": "backend_error", "message": "Confirmed native failure", "details": None}
    return value


class DurableBroker:
    """A separate durable native-effect double, with idempotent original recovery."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "native.sqlite3"
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY,intent TEXT NOT NULL)")
        self.submits, self.inspects, self.cancels = [], [], []
        self.status, self.result_status, self.result = "running", "pending", 0
        self.uncertain = False
        self.fail_after = False
        self.fail_inspect = False
        self.entered = self.release = None

    def observe(self, intent, *, create=True):
        # Read using a separate connection: business intent must have committed.
        with sqlite3.connect(self.root / "provider" / "batch.sqlite3") as db:
            fixed = db.execute("SELECT intent FROM calls WHERE call_id=?", (intent["call_id"],)).fetchone()
            assert fixed and json.loads(fixed[0]) == intent
        if self.entered is not None:
            self.entered.set()
            assert self.release.wait(10)
        encoded = json.dumps(intent, sort_keys=True)
        with sqlite3.connect(self.path) as db:
            prior = db.execute("SELECT intent FROM effects WHERE id=?", (intent["submission_id"],)).fetchone()
            if prior is None:
                if not create:
                    raise OSError("No original native intent has been admitted.")
                db.execute("INSERT INTO effects VALUES(?,?)", (intent["submission_id"], encoded))
            else:
                assert prior[0] == encoded
        return snapshot(intent["call_id"], self.status, result_status=self.result_status,
                        result=self.result, uncertain=self.uncertain)

    def submit(self, intent):
        self.submits.append(copy.deepcopy(intent))
        value = self.observe(intent)
        if self.fail_after:
            self.fail_after = False
            raise OSError("response lost after native effect")
        return value

    def inspect(self, intent):
        self.inspects.append(copy.deepcopy(intent))
        if self.fail_inspect:
            raise OSError("original execution is temporarily unavailable")
        return self.observe(intent, create=False)

    def cancel(self, intent, cancel_id):
        self.cancels.append((copy.deepcopy(intent), cancel_id))
        return {"accepted": True, "snapshot": self.observe(intent, create=False)}

    def count(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT count(*) FROM effects").fetchone()[0]


def adapter(root, broker, **changes):
    options = {"deployment": {"implementation": "real-test-broker-v1"}, "coordinator_id": "test-coordinator",
               "operation": "evaluate", "arguments_schema": {"type": "integer"},
               "result_schema": {"type": ["integer", "null"]}, "initialization_schema": {"type": "null"},
               "config": {"opaque": ["fixed", 1]}, "broker": broker}
    options.update(changes)
    return BatchAdapter(Path(root) / "provider", **options)


PROCESS = r'''
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from test_batch_adapter import DurableBroker, adapter
root, mode = Path(sys.argv[1]), sys.argv[2]
class Broker(DurableBroker):
    def submit(self, intent):
        result = super().submit(intent)
        if mode == "after_effect": os._exit(77)
        return result
service = adapter(root, Broker(root))
if mode == "before_broker":
    service._broker_observe = lambda *args: os._exit(78)
service.dispatcher.dispatch(json.load(sys.stdin))
os._exit(79)
'''


class BatchAdapterTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.broker = DurableBroker(self.root)
        self.adapter = adapter(self.root, self.broker)
        self.counter = 0
        self.session = self.dispatch("open", {"mode": "create", "config": {"opaque": ["fixed", 1]},
                                             "initial": None, "events": []}, "open-one")["value"]
        self.connection = self.session["connection_id"]
        self.positions = {}

    def request(self, method, params, identity=None):
        self.counter += 1
        return {"id": identity or "request-" + str(self.counter), "method": method, "params": params}

    def dispatch(self, method, params, identity=None):
        return self.adapter.dispatcher.dispatch(self.request(method, params, identity))

    def poll(self, after=None, limit=100, identity=None):
        return self.dispatch("poll", {"connection_id": self.connection, "after": after, "limit": limit}, identity)

    def receipt(self, identity=None, *, cursor=None):
        metadata = self.adapter.session_metadata(self.connection)
        cursor = cursor or metadata["cursor"]
        messages = self.adapter.outbox_prefix(self.connection, cursor)
        for message in messages:
            self.positions.setdefault(message["message_id"], len(self.positions) + 1)
        return {"receipt_id": identity or "receipt-" + str(time.time_ns()), "provider_id": self.adapter.provider_id,
                "connection_id": self.connection, "system_id": self.session["system_id"], "cursor": cursor,
                "boundary": {"position": max(self.positions.values(), default=0), "wall_time": time.time(), "system_time": None},
                "messages": [{**{key: message[key] for key in ("message_id", "sender_id", "sequence")},
                              "position": self.positions[message["message_id"]]} for message in messages]}

    def access_request(self, active=True, revision=0, identity=None):
        return self.request("set_access", {"connection_id": self.connection, "assignment_id": "assignment-one",
                            "expected_revision": revision, "active": active, "control": None}, identity)

    def grant(self):
        request = self.access_request(identity="grant-one")
        self.assertEqual(self.adapter.dispatcher.dispatch(request)["outcome"], "unconfirmed")
        self.adapter.acknowledge(self.receipt())
        result = self.adapter.dispatcher.dispatch(request)
        self.assertEqual(result["outcome"], "ok", result)
        return result

    def submission(self, call="call-one", *, sequence=1, arguments=4, revision=1, identity=None):
        message = {"message_id": "core-message-" + call, "sender_id": "actual-core-sender",
                   "system_id": self.session["system_id"], "sequence": sequence, "system_time": None,
                   "payload": {"type": "call", "call_id": call, "operation": "evaluate", "arguments": arguments}}
        return self.request("submit_call", {"connection_id": self.connection, "assignment_id": "assignment-one",
                            "revision": revision, "message": message}, identity)

    def submit(self, **kwargs):
        return self.adapter.dispatcher.dispatch(self.submission(**kwargs))

    def inspect(self, call="call-one", identity=None):
        return self.dispatch("inspect_call", {"connection_id": self.connection, "call_id": call}, identity)

    def test_open_describe_and_deployment_are_fixed_across_reopen(self):
        description = self.dispatch("describe", None)
        self.assertEqual(description["value"]["open_modes"], ["create"])
        original_id = self.adapter.provider_id
        self.adapter = adapter(self.root, self.broker)
        self.assertEqual(self.adapter.provider_id, original_id)
        opened = self.dispatch("open", {"mode": "create", "config": {"opaque": ["fixed", 1]},
                              "initial": None, "events": []}, "open-one")
        self.assertEqual(opened["value"], self.session)
        other = self.dispatch("open", {"mode": "create", "config": {"opaque": ["fixed", 1]}, "initial": None, "events": []})
        self.assertNotEqual(other["value"]["system_id"], self.session["system_id"])
        with self.assertRaises(BatchConflict):
            adapter(self.root, self.broker, config={"different": True})

    def test_constructor_recovers_interrupted_initialization_but_missing_history_fails(self):
        other = self.root / "other"
        with patch("optpilot.sdk.batch_adapter.RequestJournal", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                adapter(other, self.broker)
        recovered = adapter(other, self.broker)
        (recovered.store.directory / "requests.sqlite3").unlink()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            adapter(other, self.broker)

    def test_unsupported_methods_and_bad_open_do_not_create_sessions(self):
        for method, params in (("advance", {"connection_id": self.connection, "until": {"seconds": 1}}),
                               ("extension", {"connection_id": self.connection, "name": "snapshot", "arguments": None})):
            self.assertEqual(self.dispatch(method, params)["outcome"], "unsupported")
        for change, outcome in (({"mode": "connect"}, "unsupported"), ({"events": ["event"]}, "unsupported"),
                                ({"initial": 1}, "rejected"), ({"config": {}}, "rejected")):
            params = {"mode": "create", "config": {"opaque": ["fixed", 1]}, "initial": None, "events": [], **change}
            self.assertEqual(self.dispatch("open", params)["outcome"], outcome)
        with self.adapter.store.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 1)

    def test_control_requires_new_post_transition_ack_and_freezes_first_eligible_receipt(self):
        old = self.receipt("old")
        self.adapter.acknowledge(old)
        request = self.access_request()
        self.assertEqual(self.adapter.dispatcher.dispatch(request)["outcome"], "unconfirmed")
        self.adapter.acknowledge(old)
        self.assertEqual(self.adapter.dispatcher.dispatch(request)["outcome"], "unconfirmed")
        fresh = self.receipt("fresh")
        self.adapter.acknowledge(fresh)
        self.adapter.acknowledge(self.receipt("later"))
        self.adapter = adapter(self.root, self.broker)
        result = self.adapter.dispatcher.dispatch(request)
        self.assertEqual(result["value"]["boundary"], fresh["boundary"])
        self.assertEqual(self.adapter.dispatcher.dispatch(request), result)

    def test_control_cas_and_pending_grant_prevent_new_admission(self):
        grant = self.access_request()
        self.adapter.dispatcher.dispatch(grant)
        blocked = self.submit(call="early", sequence=1)
        self.assertEqual(blocked["value"]["status"], "rejected")
        competing = self.adapter.dispatcher.dispatch(self.access_request())
        self.assertEqual(competing["outcome"], "unconfirmed")
        self.adapter.acknowledge(self.receipt())
        self.assertEqual(self.adapter.dispatcher.dispatch(grant)["outcome"], "ok")
        stale = self.adapter.dispatcher.dispatch(self.access_request())
        self.assertEqual(stale["outcome"], "rejected")
        self.assertEqual(self.broker.count(), 0)

    def test_call_replay_precedes_live_controls_and_method_result_is_immutable(self):
        self.grant()
        original = self.submission(identity="submit-original")
        first = self.adapter.dispatcher.dispatch(original)
        revoke = self.access_request(False, 1)
        self.adapter.dispatcher.dispatch(revoke)
        self.broker.status, self.broker.result_status, self.broker.result = "succeeded", "available", None
        self.assertEqual(self.adapter.dispatcher.dispatch(original), first)
        retry = {**original, "id": "another-submit-method"}
        self.assertIsNone(self.adapter.dispatcher.dispatch(retry)["value"]["result"])
        rejected = self.submit(call="after-revoke", sequence=2)
        self.assertEqual(rejected["value"]["status"], "rejected")
        self.assertEqual(self.broker.count(), 1)
        self.assertEqual(len({item["submission_id"] for item in self.broker.submits}), 1)

    def test_changed_call_or_method_identity_is_rejected_and_retained(self):
        self.grant()
        original = self.submission(identity="fixed-method")
        first = self.adapter.dispatcher.dispatch(original)
        changed = copy.deepcopy(original)
        changed["params"]["message"]["payload"]["arguments"] = 8
        self.assertEqual(self.adapter.dispatcher.dispatch(changed)["error"]["code"], "identity_conflict")
        changed["id"] = "different-method"
        self.assertEqual(self.adapter.dispatcher.dispatch(changed)["error"]["code"], "identity_conflict")
        self.assertEqual(self.adapter.dispatcher.dispatch(original), first)
        with self.adapter.store.database() as db:
            self.assertGreater(db.execute("SELECT count(*) FROM evidence WHERE kind='request_rejected'").fetchone()[0], 0)
        self.assertEqual(self.broker.count(), 1)

    def test_duplicate_concurrent_call_identity_has_one_business_intent(self):
        self.grant()
        requests = [self.submission(identity="parallel-" + str(n)) for n in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.adapter.dispatcher.dispatch, requests))
        self.assertTrue(all(value["outcome"] == "ok" for value in results), results)
        self.assertEqual(self.broker.count(), 1)
        self.assertEqual(len({item["submission_id"] for item in self.broker.submits}), 1)
        messages = self.adapter.outbox_prefix(self.connection)
        self.assertEqual(sum(message["payload"]["type"] == "call" for message in messages), 1)

    def test_revocation_cas_runs_while_accepted_native_call_is_in_flight(self):
        self.grant()
        self.broker.entered, self.broker.release = threading.Event(), threading.Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(self.submit)
            self.assertTrue(self.broker.entered.wait(5))
            revoke = self.access_request(False, 1)
            self.assertEqual(self.adapter.dispatcher.dispatch(revoke)["outcome"], "unconfirmed")
            rejected = self.submit(call="too-late", sequence=2)
            self.assertEqual(rejected["value"]["status"], "rejected")
            self.adapter.acknowledge(self.receipt())
            self.assertEqual(self.adapter.dispatcher.dispatch(revoke)["outcome"], "ok")
            self.broker.release.set()
            self.assertEqual(pending.result(timeout=5)["outcome"], "ok")
        self.assertEqual(self.broker.count(), 1)

    def test_outbox_preserves_core_envelope_and_adapter_sequences_cursor_and_poll_return(self):
        self.grant()
        original = self.submission()
        self.adapter.dispatcher.dispatch(original)
        first = self.poll(limit=1, identity="fixed-poll")
        self.assertEqual(first["value"]["messages"], [original["params"]["message"]])
        self.broker.status, self.broker.result_status, self.broker.result = "succeeded", "available", 0
        self.inspect()
        self.assertEqual(self.poll(limit=1, identity="fixed-poll"), first)
        rest = self.poll(after=first["value"]["cursor"])["value"]
        messages = self.adapter.outbox_prefix(self.connection)
        sender = self.adapter.session_metadata(self.connection)["sender_id"]
        sequences = [message["sequence"] for message in messages if message["sender_id"] == sender]
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        self.assertEqual(rest["messages"], messages[1:])
        self.adapter = adapter(self.root, self.broker)
        self.assertEqual(self.poll(after=first["value"]["cursor"])["value"]["messages"], messages[1:])
        self.assertTrue(any(item["payload"] == {"type": "call_result", "call_id": "call-one", "result": 0} for item in messages))

    def test_receipt_prefix_identity_position_and_rewind_checks_are_atomic(self):
        self.grant()
        self.submit()
        good = self.receipt("fixed-receipt")
        for mutation in (lambda r: r.update(provider_id="wrong"), lambda r: r["messages"].pop(),
                         lambda r: r["messages"][0].update(message_id="wrong"),
                         lambda r: r["messages"][0].update(position=True),
                         lambda r: r["messages"][1].update(position=r["messages"][0]["position"])):
            bad = copy.deepcopy(good)
            mutation(bad)
            with self.assertRaises(ValueError):
                self.adapter.acknowledge(bad)
        self.adapter.acknowledge(good)
        self.assertEqual(self.adapter.acknowledge(good), good)
        bad = copy.deepcopy(good)
        bad["boundary"]["wall_time"] += 0.000001
        with self.assertRaises(BatchConflict):
            self.adapter.acknowledge(bad)
        old = self.receipt("rewind")
        old["boundary"]["wall_time"] = self.session["boundary"]["wall_time"]
        with self.assertRaises(ValueError):
            self.adapter.acknowledge(old)
        self.assertEqual(self.poll()["value"]["boundary"], good["boundary"])

    def test_receipt_core_positions_need_not_follow_echo_outbox_order(self):
        self.grant()
        self.submit()
        receipt = self.receipt()
        receipt["messages"][0]["position"], receipt["messages"][1]["position"] = 2, 1
        self.adapter.acknowledge(receipt)
        self.assertEqual(self.adapter.acknowledge(receipt), receipt)

    def test_broker_lost_response_reconciles_original_and_preserves_pending_uncertainty(self):
        self.grant()
        self.broker.fail_after = True
        original = self.submission()
        pending = self.adapter.dispatcher.dispatch(original)
        self.assertEqual(pending["outcome"], "unconfirmed")
        self.assertTrue(pending["value"]["uncertainty"])
        self.broker.fail_after = True
        self.assertEqual(self.adapter.dispatcher.dispatch(original)["outcome"], "unconfirmed")
        self.adapter = adapter(self.root, self.broker)
        result = self.adapter.dispatcher.dispatch(original)
        self.assertEqual(result["outcome"], "ok")
        self.assertFalse(result["value"]["uncertainty"])
        self.assertEqual(len({item["submission_id"] for item in self.broker.submits}), 1)
        self.assertEqual(self.broker.count(), 1)

    def process_loss(self, mode, expected):
        self.grant()
        original = self.submission(identity="crashing-submit")
        completed = subprocess.run([sys.executable, "-c", PROCESS, str(self.root), mode, str(Path(__file__).parent)],
                                   input=json.dumps(original), text=True, capture_output=True, timeout=20)
        self.assertEqual(completed.returncode, expected, completed.stderr)
        broker = DurableBroker(self.root)
        self.adapter = adapter(self.root, broker)
        if mode == "before_broker":
            self.assertEqual(self.inspect()["outcome"], "unconfirmed")
            self.assertEqual(broker.count(), 0)
        result = self.adapter.dispatcher.dispatch(original)
        self.assertEqual(result["outcome"], "ok", result)
        self.assertEqual(broker.count(), 1)
        self.assertEqual(len(broker.submits), 0 if mode == "after_reply" else 1)
        self.assertEqual(len(broker.inspects), 1 if mode == "before_broker" else 0)
        self.assertEqual(self.adapter.dispatcher.dispatch(original), result)

    def test_actual_process_crash_after_native_effect_recovers_original(self):
        self.process_loss("after_effect", 77)

    def test_actual_process_crash_before_broker_dispatch_recovers_original_intent(self):
        self.process_loss("before_broker", 78)

    def test_actual_process_loss_after_terminal_save_replays_without_broker(self):
        self.process_loss("after_reply", 79)

    def test_invalid_business_result_is_retained_raw_and_late_valid_result_recovers(self):
        self.grant()
        self.broker.status, self.broker.result_status, self.broker.result = "succeeded", "available", {"invalid": True}
        original = self.submission()
        invalid = self.adapter.dispatcher.dispatch(original)
        self.assertEqual(invalid["value"]["result_status"], "incomplete")
        with self.adapter.store.database() as db:
            raw = decode(db.execute("SELECT value FROM evidence WHERE kind='broker_observation' ORDER BY sequence DESC LIMIT 1").fetchone()[0])
        self.assertEqual(raw["snapshot"]["result"], {"invalid": True})
        self.broker.result = None
        recovered = self.inspect()
        self.assertIsNone(recovered["value"]["result"])
        self.assertEqual(self.adapter.dispatcher.dispatch(original), invalid)

    def test_terminal_status_and_acquired_result_cannot_be_overwritten(self):
        self.grant()
        self.broker.status, self.broker.result_status, self.broker.result = "succeeded", "available", 0
        first = self.submit()["value"]
        self.broker.result = 99
        self.assertEqual(self.inspect()["value"]["result"], 0)
        self.broker.status, self.broker.result_status = "failed", "unavailable"
        self.assertEqual(self.inspect()["value"]["status"], "succeeded")
        self.assertEqual(self.inspect()["value"]["result"], first["result"])

    def test_repeated_uncertainty_transitions_have_distinct_ordered_messages(self):
        self.grant()
        self.submit()
        for uncertain in (True, False, True, False):
            self.broker.uncertain = uncertain
            self.inspect()
        messages = self.adapter.outbox_prefix(self.connection)
        states = [item["payload"]["snapshot"]["uncertainty"] for item in messages
                  if item["payload"]["type"] == "call_status"]
        self.assertEqual(states[-4:], [True, False, True, False])
        self.inspect()
        self.assertEqual(self.adapter.outbox_prefix(self.connection), messages)

    def test_regressed_status_cannot_confirm_terminal_execution_but_can_supply_result(self):
        self.grant()
        self.broker.status, self.broker.uncertain = "succeeded", True
        self.submit()
        self.broker.status, self.broker.uncertain = "running", False
        self.broker.result_status, self.broker.result = "available", 0
        result = self.inspect()["value"]
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["uncertainty"])
        self.assertEqual(result["result"], 0)
        closed = self.dispatch("close", {"connection_id": self.connection, "action": "terminate"})
        self.assertEqual(closed["outcome"], "unconfirmed")

    def test_cancellation_identity_is_bound_and_accepted_does_not_mean_stopped(self):
        self.grant()
        self.submit()
        params = {"connection_id": self.connection, "call_id": "call-one", "cancel_id": "cancel-one"}
        first = self.dispatch("cancel_call", params)
        self.assertTrue(first["value"]["accepted"])
        self.assertEqual(first["value"]["snapshot"]["status"], "running")
        self.broker.status, self.broker.result_status = "cancelled", "unavailable"
        again = self.dispatch("cancel_call", params)
        self.assertEqual(again["value"], first["value"])
        self.assertEqual(len(self.broker.cancels), 1)
        self.submit(call="other", sequence=2)
        conflict = self.dispatch("cancel_call", {**params, "call_id": "other"})
        self.assertEqual(conflict["error"]["code"], "identity_conflict")

    def test_disconnect_does_not_stop_call_and_terminate_waits_for_confirmed_stop(self):
        self.grant()
        self.submit()
        closed = self.dispatch("close", {"connection_id": self.connection, "action": "disconnect"})
        self.assertEqual(closed["value"], {"disconnected": True, "terminated": False})
        self.assertEqual(self.broker.cancels, [])
        self.assertEqual(self.inspect()["value"]["status"], "running")
        request = self.request("close", {"connection_id": self.connection, "action": "terminate"})
        self.assertEqual(self.adapter.dispatcher.dispatch(request)["outcome"], "unconfirmed")
        self.broker.status, self.broker.result_status, self.broker.uncertain = "cancelled", "unavailable", True
        self.assertEqual(self.adapter.dispatcher.dispatch(request)["outcome"], "unconfirmed")
        self.broker.uncertain = False
        result = self.adapter.dispatcher.dispatch(request)
        self.assertEqual(result["value"], {"disconnected": True, "terminated": True})
        self.assertEqual(len(self.broker.cancels), 1)


if __name__ == "__main__":
    unittest.main()
