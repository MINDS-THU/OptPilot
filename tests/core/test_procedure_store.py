"""Durable Procedure stream accounting and migration."""

from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from optpilot._database_migrations import open_database
from optpilot._procedure_store import SCHEMA, ProcedureConflict, Store, encode


@unittest.skipUnless(os.name == "posix", "Procedure store requires POSIX flock")
class ProcedureStoreTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.binding = {"implementation": "fixed"}
        self.contract = {"input": {"start": {"program_run_id": "actor"},
            "services": {"read_definition": {"params_schema": True, "result_schema": True}}}}

    def request(self, identity="q"):
        return {"id": identity, "method": "read_definition", "params": {"ref": "参考"}}

    def usage(self, store):
        run = store.read("original")
        return tuple(run[field] for field in ("wire_count", "wire_bytes", "reply_count", "reply_bytes"))

    def test_legacy_history_is_preserved_and_backfilled_only_for_the_original_binding(self):
        path = self.root / "procedure.sqlite3"
        version_one = replace(SCHEMA, migrations=SCHEMA.migrations[:1])
        sent = encode({"id": "q", "outcome": "ok", "value": "记录"})
        outbound = encode({"type": "program_started", "program_run_id": "actor"})
        with closing(open_database(path, version_one)) as db, db:
            db.execute("INSERT INTO provider VALUES (1,?,?)", ("original-provider", encode(self.binding)))
            db.execute("""INSERT INTO runs(submission,program_run_id,native_id,request,phase,data,accepted_at,wire_count,wire_bytes)
                       VALUES ('original','actor','native',?,'admitted','{}',0,3,80)""", (encode(self.contract),))
            db.execute("INSERT INTO requests(submission,request_id,request,reply,terminal) VALUES ('original','q',?,?,1)",
                       (encode(self.request()), sent))
            db.executemany("INSERT INTO outbox(submission,request_id,frame,state) VALUES ('original',?,?,?)",
                           [(None, outbound, "sent"), ("q", sent, "sending")])

        with self.assertRaisesRegex(ProcedureConflict, "binding differs"):
            Store(self.root, {"implementation": "changed"})
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

        store = Store(self.root, self.binding)
        count, size = 2, sum(len(raw.encode()) for raw in (sent, outbound))
        self.assertEqual(store.identity, "original-provider")
        self.assertEqual(store.read("original")["native_id"], "native")
        self.assertEqual(self.usage(store), (3, 80, count, size))
        self.assertTrue(list(self.root.glob("procedure.sqlite3.backup-v1-*.sqlite3")))

        # Retrying while the old delivery is uncertain reuses it. A retry after
        # a recorded pipe write enqueues another physical delivery.
        store.ingest("original", self.request(), wire_bytes=19, maximum=1024)
        self.assertEqual(self.usage(store), (4, 99, count, size))
        with store.database(write=True) as db:
            db.execute("UPDATE outbox SET state='sent' WHERE request_id='q'")
        store.ingest("original", self.request(), wire_bytes=19, maximum=1024)
        reopened = Store(self.root, self.binding)
        self.assertEqual(self.usage(reopened), (5, 118, count + 1, size + len(sent.encode())))
        with reopened.database() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT frame,state FROM outbox ORDER BY sequence")],
                             [(outbound, "sent"), (sent, "sent"), (sent, "pending")])

    def test_stream_limits_allow_exact_capacity_and_roll_back_on_overflow(self):
        store = Store(self.root, self.binding)
        store.admit("original", self.contract)
        request = self.request()
        reply = {"id": "q", "outcome": "ok", "value": "记录"}
        exact_reply_bytes = len(encode(reply).encode())

        with patch("optpilot._procedure_store.MAX_STREAM_BYTES", exact_reply_bytes):
            store.ingest("original", request, wire_bytes=exact_reply_bytes, maximum=1024)
            with self.assertRaisesRegex(ValueError, "reply stream exceeded"):
                store.reply("original", {**reply, "value": "记录本"}, 1024)
            self.assertEqual(self.usage(store), (1, exact_reply_bytes, 0, 0))
            with store.database() as db:
                self.assertEqual(tuple(db.execute("SELECT reply,terminal FROM requests").fetchone()), (None, 0))
            store.reply("original", reply, 1024)
            with self.assertRaisesRegex(ValueError, "request stream exceeded"):
                store.ingest("original", self.request("q2"), wire_bytes=1, maximum=1024)

        with patch("optpilot._procedure_store.MAX_STREAM_FRAMES", 2):
            store.ingest("original", request, wire_bytes=20, maximum=1024)
            self.assertEqual(self.usage(store), (2, exact_reply_bytes + 20, 1, exact_reply_bytes))
            with self.assertRaisesRegex(ValueError, "request stream exceeded"):
                store.ingest("original", self.request("q2"), wire_bytes=20, maximum=1024)
            with store.database(write=True) as db:
                db.execute("UPDATE outbox SET state='sent'")
                store._enqueue(db, "original", reply)
            with store.database(write=True) as db:
                store._enqueue(db, "original", reply)
                with self.assertRaisesRegex(ValueError, "reply stream exceeded"):
                    store._enqueue(db, "original", {**reply, "id": "q2"})
            self.assertEqual(self.usage(store), (2, exact_reply_bytes + 20, 2, 2 * exact_reply_bytes))
