"""Strict teardown classification: offline counterexamples and two tiny hosts."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import _callback_close_observer as observer
import test_evaluation_lifecycle as lifecycle_fixture
from interactive_job_shop_fixture import INITIALIZATION_SCHEMA, register_interactive_environment
from optpilot._evaluation_lifecycle import record_evaluation_activity_end, seal_evaluation
from optpilot._experiment_store import database, encode
from optpilot.callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host


def ready():
    value = {"run_id": "run", "ready": True, "sealed_at": 2, "activity_ended_at": 1, "blockers": [],
             "connections": [{"same_host": True, "evaluation_run_id": "run", "disconnected_at": 1,
                              "termination_confirmed_at": 1}], "controls": []}
    value["snapshot_sha256"] = observer._digest(value)
    return value


class FakeProcess:
    pid = 12345

    def __init__(self):
        self.returncode = None
        self.signals = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.signals.append("terminate")

    def kill(self):
        self.signals.append("kill")


def fake_host():
    peer = SimpleNamespace(closed=threading.Event())
    peer.close = peer.closed.set
    return SimpleNamespace(process=FakeProcess(), _peer=peer, _runtime=SimpleNamespace(pending_count=0, diagnostics=b""),
                           _closed=False, state_dir=Path("/fixture/host"))


def normal_close(host, code=71):
    host._closed = True
    host._peer.close()
    host.process.returncode = code
    host.process.wait(timeout=5)


class CallbackCloseObserverTests(unittest.TestCase):
    def observe(self, host=None, close=normal_close, evidence=None):
        host = host or fake_host()
        records = []
        observer.observe_close(host, close, run_id="run", persist=records.append,
                               preconditions=lambda *_: deepcopy(ready() if evidence is None else evidence))
        self.assertEqual(len(records), 2)
        self.assertFalse(records[0]["close_returned"])
        self.assertNotIn("classification", records[0])
        return records[-1]

    def test_zero_and_owner_watch_code_need_complete_observed_close(self):
        for code in (0, 71):
            with self.subTest(code=code):
                value = self.observe(close=lambda host: normal_close(host, code))
                self.assertEqual(value["classification"], "operator_close", value)
                self.assertEqual(value["waits"][-1]["returncode"], code)
                self.assertTrue(value["peer_closes"][0]["operator_thread"])

    def test_preexisting_exit_even_zero_is_not_operator_close(self):
        for code in (0, 71, -9):
            host = fake_host()
            host.process.returncode = code
            self.assertEqual(self.observe(host)["classification"], "unconfirmed")

    def test_peer_closed_before_cleanup_is_not_operator_close(self):
        host = fake_host()
        host._peer.close()
        self.assertEqual(self.observe(host)["classification"], "unconfirmed")

    def test_pending_request_or_detached_transport_blocks_classification(self):
        for runtime in (None, SimpleNamespace(pending_count=1, diagnostics=b"")):
            host = fake_host()
            host._runtime = runtime
            self.assertEqual(self.observe(host)["classification"], "unconfirmed")

    def test_already_closed_host_does_not_gain_new_success_evidence(self):
        host = fake_host()
        host._closed = True
        self.assertEqual(self.observe(host)["classification"], "unconfirmed")

    def test_unsealed_ledger_or_live_work_refuses_owner_watch_code(self):
        for change in ({"sealed_at": None}, {"activity_ended_at": None},
                       {"ready": False, "blockers": [{"path": "executions/live", "message": "running"}]},
                       {"run_id": "another-run"}, {"connections": []},
                       {"controls": [{"active": 1, "pending_journal_id": None}]},
                       {"controls": [{"active": 0, "pending_journal_id": "pending"}]}):
            with self.subTest(change=change):
                evidence = {**ready(), **change}
                evidence["snapshot_sha256"] = observer._digest({k: v for k, v in evidence.items() if k != "snapshot_sha256"})
                self.assertEqual(self.observe(evidence=evidence)["classification"], "unconfirmed")

    def test_snapshot_tampering_is_rejected(self):
        evidence = ready()
        evidence["sealed_at"] = 999
        self.assertEqual(self.observe(evidence=evidence)["classification"], "unconfirmed")

    def test_other_exit_codes_and_missing_wait_are_rejected(self):
        for code in (1, 2, -9, None):
            self.assertEqual(self.observe(close=lambda host: normal_close(host, code))["classification"], "unconfirmed")
        def no_wait(host):
            host._closed = True
            host._peer.close()
            host.process.returncode = 71
        self.assertEqual(self.observe(close=no_wait)["classification"], "unconfirmed")

    def test_forced_signal_is_not_normal_operator_close(self):
        def forced(host):
            host.process.terminate()
            normal_close(host)
        value = self.observe(close=forced)
        self.assertEqual(value["classification"], "unconfirmed")
        self.assertEqual(value["forced_actions"][0]["action"], "terminate")

    def test_wait_timeout_then_success_is_still_rejected(self):
        host = fake_host()
        attempts = []
        def wait(timeout=None):
            attempts.append(timeout)
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired("callback", timeout)
            return host.process.returncode
        host.process.wait = wait
        def retried(host):
            host._closed = True
            host._peer.close()
            try:
                host.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host.process.returncode = 71
                host.process.wait(timeout=5)
        self.assertEqual(self.observe(host, close=retried)["classification"], "unconfirmed")
        self.assertIs(host.process.wait, wait)

    def test_inverted_chronology_is_rejected(self):
        value = self.observe()
        value["close_started_monotonic_ns"] = value["ended_monotonic_ns"] + 1
        self.assertEqual(observer.classify_close(value)["classification"], "unconfirmed")

    def test_71_peer_close_and_wait_must_be_inside_close_in_causal_order(self):
        original = self.observe()
        corruptions = (
            ("peer_closes", "started_monotonic_ns", original["close_started_monotonic_ns"] - 1),
            ("peer_closes", "ended_monotonic_ns", original["waits"][0]["started_monotonic_ns"] + 1),
            ("peer_closes", "ended_monotonic_ns", original["close_ended_monotonic_ns"] + 1),
            ("waits", "started_monotonic_ns", original["close_started_monotonic_ns"] - 1),
            ("waits", "ended_monotonic_ns", original["close_ended_monotonic_ns"] + 1),
            ("waits", "ended_monotonic_ns", original["waits"][0]["started_monotonic_ns"] - 1),
            ("waits", "ended_monotonic_ns", None),
        )
        for group, key, timestamp in corruptions:
            with self.subTest(group=group, key=key, timestamp=timestamp):
                receipt = deepcopy(original)
                receipt[group][0][key] = timestamp
                self.assertEqual(observer.classify_close(receipt)["classification"], "unconfirmed")

    def test_loss_between_initial_snapshot_and_operator_peer_close_is_rejected(self):
        def lost(host):
            host._peer.closed.set()
            normal_close(host)
        self.assertEqual(self.observe(close=lost)["classification"], "unconfirmed")

    def test_reader_close_racing_after_operator_snapshot_is_not_operator_close(self):
        host = fake_host()
        operator = threading.get_ident()
        def raced_close():
            if threading.get_ident() == operator:
                reader = threading.Thread(target=host._peer.close)
                reader.start()
                reader.join(timeout=1)
                self.assertFalse(reader.is_alive())
            else:
                host._peer.closed.set()
        host._peer.close = raced_close
        value = self.observe(host)
        self.assertFalse(value["peer_closes"][0]["before"]["peer_closed"])
        self.assertEqual(value["classification"], "unconfirmed")
        self.assertTrue(any("another thread" in reason for reason in value["reasons"]))

    def test_reader_finally_after_operator_close_is_allowed(self):
        host = fake_host()
        def closed_then_reader(host):
            normal_close(host)
            reader = threading.Thread(target=host._peer.close)
            reader.start()
            reader.join(timeout=1)
            self.assertFalse(reader.is_alive())
        value = self.observe(host, close=closed_then_reader)
        self.assertEqual(value["classification"], "operator_close", value)

    def test_71_without_explicit_peer_close_is_rejected(self):
        def lost(host):
            host._closed = True
            host._peer.closed.set()
            host.process.returncode = 71
            host.process.wait()
        self.assertEqual(self.observe(close=lost)["classification"], "unconfirmed")

    def test_close_exception_propagates_after_receipt(self):
        records = []
        def broken(host):
            normal_close(host)
            raise RuntimeError("original close failed")
        with self.assertRaisesRegex(RuntimeError, "original close failed"):
            observer.observe_close(fake_host(), broken, run_id="run", persist=records.append,
                                   preconditions=lambda *_: ready())
        self.assertEqual(records[-1]["classification"], "unconfirmed")
        self.assertIn("original close failed", records[-1]["close_exception"])

    def test_evidence_failure_still_runs_original_close(self):
        host, records = fake_host(), []
        def unavailable(*_):
            raise ValueError("unavailable ledger")
        observer.observe_close(host, normal_close, run_id="run", persist=records.append, preconditions=unavailable)
        self.assertEqual(host.process.returncode, 71)
        self.assertEqual(records[-1]["classification"], "unconfirmed")

    def test_pre_observation_keyboard_interrupt_still_closes_once_then_reraises(self):
        host, records, calls = fake_host(), [], []
        def interrupted(*_):
            raise KeyboardInterrupt("during snapshot")
        def close(host):
            calls.append(host)
            normal_close(host)
        with self.assertRaisesRegex(KeyboardInterrupt, "during snapshot"):
            observer.observe_close(host, close, run_id="run", persist=records.append, preconditions=interrupted)
        self.assertEqual(calls, [host])
        self.assertEqual(host.process.returncode, 71)
        self.assertEqual(records[-1]["classification"], "unconfirmed")

    def test_partial_observer_install_failure_still_calls_original_close_once(self):
        host, records, calls = fake_host(), [], []
        original_patch = patch.object
        count = []
        def fail_second(*args, **kwargs):
            count.append(args)
            if len(count) == 2:
                raise OSError("observer install failed")
            return original_patch(*args, **kwargs)
        def close(host):
            calls.append(host)
            normal_close(host)
        with patch.object(observer.patch, "object", side_effect=fail_second):
            observer.observe_close(host, close, run_id="run", persist=records.append, preconditions=lambda *_: ready())
        self.assertEqual(calls, [host])
        self.assertEqual(host.process.returncode, 71)
        self.assertEqual(records[-1]["classification"], "unconfirmed")
        self.assertEqual(records[-1]["observation_errors"][0]["stage"], "install_observer")

    def test_before_receipt_write_failure_does_not_suppress_cleanup_or_pass(self):
        host, records = fake_host(), []
        def persist(receipt):
            if not records:
                records.append(None)
                raise OSError("disk full")
            records.append(receipt)
        observer.observe_close(host, normal_close, run_id="run", persist=persist, preconditions=lambda *_: ready())
        self.assertEqual(host.process.returncode, 71)
        self.assertEqual(records[-1]["classification"], "unconfirmed")

    def test_final_receipt_write_failure_raises_and_invalidates_collected_receipt(self):
        host, records = fake_host(), []
        def persist(receipt):
            records.append(receipt)
            if "classification" in receipt:
                raise OSError("final fsync failed")
        with self.assertRaises(observer.ReceiptPersistenceError) as caught:
            observer.observe_close(host, normal_close, run_id="run", persist=persist, preconditions=lambda *_: ready())
        self.assertEqual(host.process.returncode, 71)
        self.assertEqual(caught.exception.receipt["classification"], "unconfirmed")
        self.assertTrue(all(item.get("classification") != "operator_close" for item in records))
        self.assertEqual(records[-1]["observation_errors"][-1]["stage"], "persist_final")

    def test_close_exception_is_not_masked_by_final_persistence_failure(self):
        def broken(host):
            normal_close(host)
            raise LookupError("close failure")
        def unavailable(receipt):
            raise OSError("all writes failed")
        with self.assertRaisesRegex(LookupError, "close failure"):
            observer.observe_close(fake_host(), broken, run_id="run", persist=unavailable,
                                   preconditions=lambda *_: ready())

    def test_legacy_posthoc_exit_record_cannot_be_promoted(self):
        self.assertEqual(observer.classify_close({"pid": 43497, "closed": True, "returncode": 71})["classification"], "unconfirmed")


class CallbackClosureLedgerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = lifecycle_fixture.EvaluationLifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.cleanup()
        self.fixture.disconnect(terminate=True, at=19)
        self.store, self.run = self.fixture.store, self.fixture.run
        self.host = SimpleNamespace(store=self.store, provider_id="offline-provider", deployment={"fixture": "offline"},
            resolution={"configuration": {"run_id": self.run}}, environment_version=self.fixture.f.fixture.environment)
        with database(self.store) as db:
            db.execute("UPDATE evaluation_connections SET resolution_json=? WHERE evaluation_run_id=?",
                       (encode({"provider_id": self.host.provider_id, "deployment": self.host.deployment}), self.run))
            db.commit()
        record_evaluation_activity_end(self.store, self.run, at=20)
        seal_evaluation(self.store, self.run, at=25)

    def test_original_snapshot_is_read_only_and_clear(self):
        path = self.store / "experiments.sqlite3"
        before = path.read_bytes()
        proof = observer.ledger_preconditions(self.host, self.run)
        self.assertTrue(proof["ready"], proof)
        self.assertEqual(proof["blockers"], [])
        self.assertEqual(before, path.read_bytes())

    def test_seal_alone_cannot_hide_changed_execution_state(self):
        with database(self.store) as db:
            value = json.loads(db.execute("SELECT state_json FROM evaluation_executions WHERE execution_id='procedure-execution'").fetchone()[0])
            value["uncertainty"] = True
            db.execute("UPDATE evaluation_executions SET state_json=? WHERE execution_id='procedure-execution'", (encode(value),))
            db.commit()
        proof = observer.ledger_preconditions(self.host, self.run)
        self.assertFalse(proof["ready"])
        self.assertTrue(any("executions/" in item["path"] for item in proof["blockers"]))

    def test_unterminated_connection_and_wrong_host_binding_are_rejected(self):
        for column, value in (("termination_confirmed_at", None), ("resolution_json", "{}")):
            with self.subTest(column=column), database(self.store) as db:
                db.execute("UPDATE evaluation_connections SET " + column + "=? WHERE evaluation_run_id=?", (value, self.run))
                db.commit()
                self.assertFalse(observer.ledger_preconditions(self.host, self.run)["ready"])

    def test_host_launch_bound_to_another_evaluation_is_rejected(self):
        self.host.resolution["configuration"]["run_id"] = "another-evaluation"
        self.assertFalse(observer.ledger_preconditions(self.host, self.run)["ready"])

    def test_current_actor_state_is_checked_despite_existing_seal(self):
        with database(self.store) as db:
            db.execute("UPDATE evaluation_actors SET activity_ended_at=NULL WHERE evaluation_run_id=?", (self.run,))
            db.commit()
        proof = observer.ledger_preconditions(self.host, self.run)
        self.assertFalse(proof["ready"])
        self.assertTrue(any("actors/" in item["path"] for item in proof["blockers"]))


@unittest.skipUnless(os.name == "posix", "Callback host requires POSIX")
class CallbackCloseNativeProbeTests(unittest.TestCase):
    def test_tiny_normal_close_and_prior_owner_loss_are_observed_without_simulation(self):
        with tempfile.TemporaryDirectory(prefix="optpilot-callback-close-probe-") as temporary:
            root = Path(temporary)
            store = root / "store"
            fixture = register_interactive_environment(store)
            deployment = {"fixture": "callback-close-probe"}
            resolution = resolve_callback_host(store, fixture["environment"], deployment=deployment,
                                               initialization_schema=INITIALIZATION_SCHEMA)
            receipts = {}
            for mode in ("normal", "prior_owner_loss"):
                host = CallbackAdapterHost(store, fixture["environment"], state_dir=root / mode,
                    deployment=deployment, coordinator_id="callback-close-probe", resolution=resolution)
                try:
                    host.attach()
                    self.assertIsNone(host.process.poll())
                    self.assertFalse(host._peer.closed.is_set())
                    if mode == "prior_owner_loss":
                        host._peer.close()
                        self.assertEqual(host.process.wait(timeout=5), 71)
                    values = []
                    observer.observe_close(host, CallbackAdapterHost.close, run_id="no-evaluation-was-run",
                                           persist=values.append)
                    receipts[mode] = values[-1]
                    self.assertEqual(values[-1]["classification"], "unconfirmed")
                    self.assertIsNotNone(values[-1]["after"]["returncode"])
                    if mode == "normal":
                        self.assertIsNone(values[-1]["before"]["returncode"])
                        self.assertFalse(values[-1]["before"]["peer_closed"])
                        self.assertIn(values[-1]["after"]["returncode"], (0, 71))
                        self.assertEqual(values[-1]["forced_actions"], [])
                    else:
                        self.assertEqual(values[-1]["before"]["returncode"], 71)
                        self.assertTrue(values[-1]["before"]["peer_closed"])
                finally:
                    host.close()
            output = os.environ.get("OPTPILOT_CALLBACK_CLOSE_PROBE_REPORT")
            if output:
                Path(output).write_text(json.dumps({"scope": "two real Callback hosts; no open/advance or Evaluation",
                    "receipts": receipts}, indent=2, ensure_ascii=False) + "\n")
