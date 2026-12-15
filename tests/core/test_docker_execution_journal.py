"""Provider-private evidence stays exact across both SQLite representations."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zlib

from optpilot import _docker_execution_journal as journal_module
from optpilot._docker_execution_journal import Journal, encode, evidence_json


@unittest.skipIf(journal_module.fcntl is None, "Provider journal requires POSIX flock")
class DockerExecutionJournalTest(unittest.TestCase):
    def test_legacy_and_compact_rows_keep_exact_payloads_and_observation_times(self):
        with TemporaryDirectory() as directory:
            config = {"provider": "test"}
            request = {"input": 1}
            data = {"phase": "created", "container_id": "fixed"}
            large = {"State": {"Status": "created"}, "text": "相同" * 1024}
            legacy = Journal(directory, config)
            legacy.admit("submission", request, data)
            with patch.object(journal_module.time, "time", return_value=10):
                legacy.save("submission", data, evidence=large)

            journal = Journal(directory, config, compress_inspections=True)
            with patch.object(journal_module.time, "time", side_effect=[11, 12, 13, 14]):
                journal.save("submission", data, evidence=large)
                journal.save("submission", data, evidence=large)
                journal.save("submission", data, evidence={})
                journal.save("submission", data, evidence=large, kind="start_receipt")
            self.assertEqual(journal.read("submission"), {"request": request, **data})
            self.assertEqual(journal.find("fixed"), "submission")

            path = Path(journal.path).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(path, uri=True)) as db:
                rows = db.execute("SELECT sequence,kind,value,observed_at FROM evidence ORDER BY sequence").fetchall()
                self.assertEqual([type(row[2]) for row in rows], [str, bytes, bytes, str, str])
                self.assertLess(len(rows[1][2]), len(encode(large).encode("utf-8")))
                self.assertEqual([(seq, kind, evidence_json(kind, value), at) for seq, kind, value, at in rows], [
                    (1, "inspection", encode(large), 10),
                    (2, "inspection", encode(large), 11),
                    (3, "inspection", encode(large), 12),
                    (4, "inspection", "{}", 13),
                    (5, "start_receipt", encode(large), 14),
                ])
                db.create_function("optpilot_evidence_json", 2, evidence_json, deterministic=True)
                result = db.execute("SELECT observed_at FROM evidence WHERE kind='inspection' AND "
                                    "json_extract(optpilot_evidence_json(kind,value), '$.State.Status')='created' "
                                    "ORDER BY sequence").fetchall()
                self.assertEqual(result, [(10,), (11,), (12,)])


class DockerEvidenceReaderTest(unittest.TestCase):
    def test_unknown_truncated_and_concatenated_streams_fail_closed(self):
        stream = zlib.compress(b'"payload"')
        for kind, value in (("inspection", b"X" + stream), ("receipt", b"Z" + stream),
                            ("inspection", b"Z" + stream[:-1]), ("inspection", b"Z" + stream + stream),
                            ("inspection", b"Z" + zlib.compress(b"\xff")), ("inspection", None)):
            with self.subTest(kind=kind, value=value), self.assertRaises(ValueError):
                evidence_json(kind, value)

    def test_bounds_the_stored_and_expanded_utf8_bytes(self):
        at_limit = '"' + 'a' * 30 + '"'
        with patch.object(journal_module, "MAX_JSON", 32):
            self.assertEqual(evidence_json("inspection", b"Z" + zlib.compress(at_limit.encode())), at_limit)
            self.assertEqual(evidence_json("inspection", '"' + 'é' * 15 + '"'), '"' + 'é' * 15 + '"')
            with self.assertRaisesRegex(ValueError, "exceeds"):
                evidence_json("inspection", b"Z" + zlib.compress(b'"' + b'a' * 31 + b'"'))
            with self.assertRaisesRegex(ValueError, "stored byte limit"):
                evidence_json("inspection", b"Z" + b"x" * 32)
            with self.assertRaisesRegex(ValueError, "byte limit"):
                evidence_json("inspection", '"' + 'é' * 16 + '"')
