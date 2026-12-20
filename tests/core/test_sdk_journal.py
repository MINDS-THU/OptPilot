"""Provider request authority survives interruption without inventing effects."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from optpilot._database_migrations import DatabaseSchemaError
from optpilot.sdk import JournalConflict, RequestJournal
import optpilot.sdk.journal as journal_module
from optpilot.sdk.protocol import ProtocolError, error_result


class JournalPlatformTest(unittest.TestCase):
    def test_missing_flock_fails_before_filesystem_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "absent" / "provider.sqlite3"
            with patch("optpilot.sdk.journal.fcntl", None):
                with self.assertRaisesRegex(NotImplementedError, "POSIX flock"):
                    RequestJournal(path, provider_id="provider", binding={})
            self.assertFalse(path.parent.exists())


@unittest.skipIf(journal_module.fcntl is None, "SDK durable journal currently requires POSIX flock")
class JournalTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "provider.sqlite3"
        self.journal = self.open()
        self.request = {"id": "request-one", "method": "open", "params": None}
        self.contract = {"mode": "action", "revision": "v1"}

    def open(self, **kwargs):
        return RequestJournal(self.path, provider_id=kwargs.pop("provider_id", "provider-one"),
                              binding=kwargs.pop("binding", {"implementation": "frozen-v1"}), **kwargs)

    def conflicts(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT COUNT(*) FROM sdk_conflicts").fetchone()[0]

    def test_intent_and_dispatch_survive_interruption_and_null_intent_is_present(self):
        with self.assertRaises(KeyboardInterrupt):
            with self.journal.claim(self.request, self.contract) as entry:
                self.assertEqual(self.open().read("request-one")["phase"], "accepted")
                entry.save_intent(None)
                self.assertEqual(self.open().read("request-one")["phase"], "prepared")
                entry.mark_dispatched()
                raise KeyboardInterrupt()
        saved = self.open().read("request-one")
        self.assertEqual(saved["phase"], "dispatched")
        self.assertIsNone(saved["intent"])
        self.assertIsNone(saved["terminal"])
        with self.journal.claim(self.request, self.contract) as entry:
            pending = error_result("unconfirmed", "native_unknown", "")
            entry.save_result(pending)
        self.assertEqual(self.open().read("request-one")["unconfirmed"], pending)
        with self.assertRaisesRegex(RuntimeError, "released"):
            entry.mark_dispatched()

    def test_terminal_null_is_immutable_and_conflict_evidence_commits(self):
        terminal = {"outcome": "ok", "value": None}
        with self.journal.claim(self.request, self.contract) as entry:
            entry.save_intent({"native": "one"})
            entry.mark_dispatched()
            entry.save_result(terminal)
            entry.save_result(terminal)
            with self.assertRaises(JournalConflict):
                entry.save_result({"outcome": "ok", "value": 0})
            with self.assertRaisesRegex(ValueError, "terminal"):
                entry.mark_dispatched()
        self.assertEqual(self.open().read("request-one")["terminal"], terminal)
        self.assertEqual(self.conflicts(), 1)

    def test_native_intent_cannot_change_before_or_after_dispatch(self):
        with self.journal.claim(self.request, self.contract) as entry:
            entry.save_intent({"native": "one"})
            with self.assertRaises(JournalConflict):
                entry.save_intent({"native": "two"})
            entry.mark_dispatched()
            entry.save_intent({"native": "one"})
            with self.assertRaises(JournalConflict):
                entry.save_intent(None)
        self.assertEqual(self.journal.read("request-one")["intent"], {"native": "one"})
        self.assertEqual(self.conflicts(), 2)

    def test_request_and_contract_conflict_on_reopen(self):
        with self.journal.claim(self.request, self.contract):
            pass
        for request, contract in (
            ({**self.request, "params": "different"}, self.contract),
            (self.request, {**self.contract, "revision": "v2"}),
            (self.request, {"mode": "read", "revision": "v1"}),
        ):
            with self.assertRaises(JournalConflict):
                with self.open().claim(request, contract):
                    self.fail("A conflicting claim must not run a handler")
        self.assertEqual(self.journal.read("request-one")["request"], self.request)
        self.assertEqual(self.conflicts(), 3)

    def test_provider_identity_and_binding_cannot_change_on_reopen(self):
        with self.journal.claim(self.request, self.contract):
            pass
        for options in ({"provider_id": "other"}, {"binding": {"implementation": "frozen-v2"}}):
            with self.assertRaises(JournalConflict):
                self.open(**options)
        self.assertEqual(self.open().read("request-one")["request"], self.request)

    def test_dispatch_requires_prepared_intent_and_unconfirmed_requires_dispatch(self):
        with self.journal.claim(self.request, self.contract) as entry:
            with self.assertRaises(ValueError):
                entry.mark_dispatched()
            with self.assertRaises(ProtocolError):
                entry.save_result(error_result("unconfirmed", "unknown", ""))
        self.assertEqual(self.open().read("request-one")["phase"], "accepted")

    def test_same_id_serializes_while_distinct_ids_are_independent(self):
        dispatched = []

        def process(index):
            with self.journal.claim(self.request, self.contract) as entry:
                if entry.snapshot()["phase"] == "accepted":
                    entry.save_intent({"native": "one"})
                    entry.mark_dispatched()
                    time.sleep(0.03)
                    dispatched.append(index)
                    entry.save_result({"outcome": "ok", "value": index})
                return entry.snapshot()["terminal"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(process, range(6)))
        self.assertEqual(len(dispatched), 1)
        self.assertTrue(all(result == results[0] for result in results))
        with self.journal.claim(self.request, self.contract):
            with self.journal.claim({**self.request, "id": "other"}, self.contract):
                self.assertIsNotNone(self.journal.read("other"))

    def test_competing_claim_timeout_preserves_original_processing(self):
        other = self.open(lock_timeout=0.03)
        with self.journal.claim(self.request, self.contract):
            with self.assertRaises(TimeoutError):
                with other.claim(self.request, self.contract):
                    self.fail("A live claim cannot be stolen")
        self.assertEqual(self.journal.read("request-one")["phase"], "accepted")

    def test_changed_future_database_is_rejected_without_upgrade(self):
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(DatabaseSchemaError):
            self.open()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)

    def test_lost_or_empty_journal_cannot_reinitialize_prior_request_authority(self):
        with self.journal.claim(self.request, self.contract) as entry:
            entry.save_intent({"native": "one"})
            entry.mark_dispatched()
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            self.open()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            self.open()
        self.assertEqual(self.path.stat().st_size, 0)

    def test_lost_provider_binding_with_prior_request_claims_is_not_adopted(self):
        with self.journal.claim(self.request, self.contract):
            pass
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM sdk_requests")
            db.execute("DELETE FROM sdk_provider")
        with self.assertRaisesRegex(ValueError, "lost its provider binding"):
            self.open()

    def test_shape_limits_nonfinite_and_corrupt_saved_identity_are_rejected(self):
        for request in ({**self.request, "extra": 1}, {**self.request, "params": float("nan")}):
            with self.assertRaises(ProtocolError):
                with self.journal.claim(request, self.contract):
                    self.fail("Invalid input must not be admitted")
        for bound in (True, 0, -1):
            with self.assertRaises(ValueError):
                self.open(max_bytes=bound)
        with self.journal.claim(self.request, self.contract):
            pass
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE sdk_requests SET request_json=replace(request_json,'request-one','tampered')")
        with self.assertRaisesRegex(ValueError, "identity"):
            self.journal.read("request-one")


if __name__ == "__main__":
    unittest.main()
