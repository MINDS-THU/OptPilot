"""Offline replay of real failed score evidence plus altered-proof regressions."""
import base64
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import unittest

from _simcraft_shared_docker_fixture import EXPECTED, SCORE
from _simcraft_shared_evidence import verify_measurement_evidence
from optpilot._content_identity import request_digest
from optpilot._experiment_store import encode


FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/simcraft-shared-native-score-failure.json'


class SharedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.original = json.loads(FIXTURE.read_text())
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        for name, table in self.original['tables'].items():
            self.db.execute(table['sql'])
            values = [[base64.b64decode(value['base64']) if isinstance(value, dict) else value for value in row]
                      for row in table['rows']]
            self.db.executemany('INSERT INTO ' + name + ' VALUES (' + ','.join('?' * len(table['columns'])) + ')', values)
        self.db.commit()
        self.measurement = self.original['measurement_id']
        self.history = deepcopy(self.original['score_input']['samples'][0]['sources']['history']['value'])

    def verify(self):
        return verify_measurement_evidence(self.db, self.measurement, self.history, ticks=[1, 2])

    def update_request(self, identity, field, change):
        value = json.loads(self.db.execute('SELECT ' + field + '_json FROM evaluation_requests WHERE journal_id=?',
                                          (identity,)).fetchone()[0])
        change(value)
        self.db.execute('UPDATE evaluation_requests SET ' + field + '_json=? WHERE journal_id=?', (encode(value), identity))

    def test_original_real_failure_input_scores_without_inventing_end_clock(self):
        namespace = {}
        exec(compile(SCORE, 'shared_score.py', 'exec'), namespace)
        value = deepcopy(self.original['score_input'])
        self.assertEqual(namespace['score'](value), EXPECTED['owner'])
        self.assertEqual(value, self.original['score_input'])
        before = self.db.total_changes
        proof = self.verify()
        self.assertEqual(self.db.total_changes, before)
        self.assertIsNone(proof['end']['system_time'])
        self.assertEqual(proof['reported_close_boundary']['system_time'], 2)
        self.assertEqual([item['receipt']['boundary']['system_time'] for item in proof['advances']], [1, 2])

    def test_different_measurement_pair_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'tick pair'):
            verify_measurement_evidence(self.db, self.measurement, self.history, ticks=[3, 4])

    def test_original_history_content_and_connection_must_match(self):
        for key, value in [('sender_id', 'foreign-stream'), ('system_id', 'foreign-system'), ('position', 7)]:
            original = self.history[0][key]
            self.history[0][key] = value
            with self.assertRaisesRegex(ValueError, 'original interval record'):
                self.verify()
            self.history[0][key] = original
        self.db.execute("UPDATE evaluation_callback_stream_connections SET sender_id='foreign-stream'")
        with self.assertRaisesRegex(ValueError, 'original interval record'):
            self.verify()

    def test_missing_native_source_association_is_rejected(self):
        self.db.execute('DELETE FROM evaluation_callback_source_associations WHERE record_id=?', (self.history[0]['record_id'],))
        with self.assertRaisesRegex(ValueError, 'source association is missing'):
            self.verify()

    def test_native_source_clock_or_creator_drift_is_rejected(self):
        row = self.db.execute('''SELECT o.* FROM evaluation_callback_source_originals o
            JOIN evaluation_callback_source_associations a USING(provider_id,source_id) WHERE a.record_id=?''',
                              (self.history[0]['record_id'],)).fetchone()
        original = json.loads(row['raw_json'])
        for key, value in [('system_time', 2), ('model_connection_id', 'foreign-owner')]:
            changed = {**original, key: value}
            self.db.execute('UPDATE evaluation_callback_source_originals SET raw_json=? WHERE provider_id=? AND source_id=?',
                            (encode(changed), row['provider_id'], row['source_id']))
            with self.assertRaisesRegex(ValueError, 'source differs'):
                self.verify()

    def test_missing_or_tampered_advance_receipt_is_rejected(self):
        proof = self.verify()
        identity = proof['advances'][0]['request']['journal_id']
        original = self.db.execute('SELECT progress_json FROM evaluation_requests WHERE journal_id=?', (identity,)).fetchone()[0]
        self.update_request(identity, 'progress', lambda value: value.pop('system_advance'))
        with self.assertRaisesRegex(ValueError, 'has not been confirmed'):
            self.verify()
        self.db.execute('UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?', (original, identity))
        self.update_request(identity, 'progress', lambda value: value['system_advance']['boundary'].update(system_time=999))
        with self.assertRaises(ValueError):
            self.verify()

    def test_missing_close_provider_acknowledgement_is_rejected(self):
        proof = self.verify()
        self.db.execute('UPDATE evaluation_callback_poll_proofs SET provider_generation=NULL WHERE poll_journal_id=?',
                        (proof['close_poll']['journal_id'],))
        with self.assertRaisesRegex(ValueError, 'confirmed provider receipt'):
            self.verify()

    def test_missing_close_wire_evidence_is_rejected(self):
        proof = self.verify()
        self.update_request(proof['close_poll']['journal_id'], 'progress', lambda value: value.pop('adapter_transport'))
        with self.assertRaises(ValueError):
            self.verify()

    def test_measured_end_cannot_adopt_reported_clock(self):
        row = self.db.execute('SELECT end_json FROM evaluation_measurements').fetchone()
        end = json.loads(row[0])
        end['system_time'] = 2
        self.db.execute('UPDATE evaluation_measurements SET end_json=?', (encode(end),))
        with self.assertRaisesRegex(ValueError, 'absent clock'):
            self.verify()

    def test_active_or_pending_control_is_rejected(self):
        for field, value in [('active', 1), ('pending_journal_id', 'unconfirmed-revoke')]:
            original = self.db.execute('SELECT ' + field + ' FROM evaluation_control_assignments').fetchone()[0]
            self.db.execute('UPDATE evaluation_control_assignments SET ' + field + '=?', (value,))
            with self.assertRaisesRegex(ValueError, 'fully revoked'):
                self.verify()
            self.db.execute('UPDATE evaluation_control_assignments SET ' + field + '=?', (original,))

    def test_revoke_wire_or_saved_control_mismatch_is_rejected(self):
        proof = self.verify()
        identity = proof['revoke']['journal_id']
        self.update_request(identity, 'progress', lambda value: value['control_change'].update(revision=3))
        with self.assertRaisesRegex(ValueError, 'control transition differs'):
            self.verify()

    def test_revoke_after_close_poll_is_rejected_even_with_matching_wire_digest(self):
        proof = self.verify()
        identity = proof['revoke']['journal_id']
        later = proof['close_poll']['accepted_at'] + 1
        self.db.execute('UPDATE evaluation_requests SET terminal_at=? WHERE journal_id=?', (later, identity))
        self.update_request(identity, 'progress', lambda value: value['adapter_transport']['received'].update(received_at=later))
        with self.assertRaisesRegex(ValueError, 'transition before close poll'):
            self.verify()


if __name__ == '__main__':
    unittest.main()
