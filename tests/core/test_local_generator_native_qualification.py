"""Offline checks for the explicit native Generator qualification launcher."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import _local_generator_native_budget as monitor
import _local_generator_native_qualification as qualification
from optpilot.definition_store import read_definition
from optpilot.evaluation_preflight import preflight_evaluation


class QualificationOfflineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='local-generator-qualification-offline-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_plan_bounds_qualification_and_keeps_observation_distinct_from_hard_limit(self):
        plan = qualification.plan()
        self.assertLessEqual(plan['qualification_seconds'], plan['supervisor_seconds'])
        self.assertLessEqual(plan['supervisor_seconds'], 900)
        self.assertEqual(plan['max_observed_submissions'], 200)
        self.assertEqual(plan['max_observed_generator_submissions'], 3)
        self.assertFalse(plan['submission_limit_is_hard'])
        self.assertFalse(plan['native_started'])

    def test_both_definitions_author_and_preflight_without_process_or_socket(self):
        with (patch('subprocess.Popen', side_effect=AssertionError('process started')),
              patch('socket.create_connection', side_effect=AssertionError('socket connected'))):
            for mode in ('success', 'cancel'):
                case = qualification.author(self.root / mode, mode, 'sha256:' + '1' * 64, sys.executable)
                result = preflight_evaluation(case['store'], case['evaluation_ref'], case['runtime'],
                                              profile='interaction', environment='factory')
                self.assertTrue(result['validation']['valid'], result)
                self.assertTrue(result['support']['valid'], result)
                definition = read_definition(case['store'], case['evaluation_ref'])['document']['spec']
                self.assertEqual(set(definition['participants']), {'search', 'control', 'reference'})
                self.assertEqual({value['meter'] for value in definition['budget']['limits']}, {'trial_count'})
                self.assertEqual(set(case['runtime']['spec']['backends']), {'generator'})
                self.assertNotIn('candidate', case['deployment'])
                self.assertFalse(case['state'].exists())
        compile(qualification.CANCEL_PROCEDURE, 'cancel-procedure.py', 'exec')

    def test_pause_stops_only_after_original_generator_native_identity(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        states = [[], [{'execution_id': 'e', 'backend_execution_id': None}],
                  [{'execution_id': 'e', 'backend_execution_id': 'a' * 64}]]
        status = {'evaluation': {'sealed_at': None}}

        def resume(**kwargs):
            self.assertFalse(kwargs['cancel_event']())
            self.assertFalse(kwargs['cancel_event']())
            self.assertTrue(kwargs['cancel_event']())
            return status

        @contextmanager
        def observe(*args):
            yield []

        with (patch.object(qualification, 'generator_identities', side_effect=states),
              patch.object(qualification, 'generator_running', side_effect=[False, True]),
              patch.object(qualification, 'resume_local_evaluation', side_effect=resume),
              patch.object(qualification, 'close_observations', observe)):
            result, original = qualification.drive(case, self.root / 'cancel.json', float('inf'), pause=True)
        self.assertEqual(result, status)
        self.assertEqual(original, states[-1])

    def test_pause_requires_running_guardian_and_original_start_receipt(self):
        identity = {'execution_id': 'e', 'submission_id': 's', 'backend_execution_id': 'a' * 64}
        state = {'status': 'accepted', 'uncertainty': False, 'native': {'guardian': {'status': 'accepted', 'started_at': None}}}
        job = {'container_id': 'a' * 64, 'status': state}
        starts = []
        @contextmanager
        def lock(_):
            yield
        @contextmanager
        def core(_):
            yield SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: [json.dumps(state)]))
        @contextmanager
        def provider():
            yield SimpleNamespace(execute=lambda *args: starts)
        backend = SimpleNamespace(journal=SimpleNamespace(lock=lock, read=lambda _: job, database=provider))
        case = {'store': self.root, 'providers': {'generator': backend}}
        with patch.object(qualification, 'read_database', core):
            self.assertFalse(qualification.generator_running(case, [identity]))
            state.update(status='running', native={'guardian': {'status': 'running', 'started_at': 1.}})
            self.assertFalse(qualification.generator_running(case, [identity]))
            starts.append([json.dumps({'returncode': 0})])
            self.assertTrue(qualification.generator_running(case, [identity]))
            starts.append([json.dumps({'returncode': 0})])
            self.assertFalse(qualification.generator_running(case, [identity]))

    def test_qualification_audits_after_cleanup_and_audit_failure_stays_failed(self):
        case = {'root': self.root, 'state': self.root, 'run_id': 'original', 'mode': 'success', 'providers': {}}
        sequence = []
        with (patch.object(qualification, 'author', return_value=case),
              patch.object(qualification, 'prepare_case'), patch.object(qualification, 'drive'),
              patch.object(qualification, 'verify_success', return_value={}),
              patch.object(qualification, 'identity_snapshot', return_value={}),
              patch.object(qualification, 'resume_local_evaluation'),
              patch.object(qualification, 'cleanup_case', side_effect=lambda *args, **kw: sequence.append('cleanup') or {'confirmed': True}),
              patch.object(qualification, 'audit_lifecycle', side_effect=lambda *args: sequence.append('audit') or (_ for _ in ()).throw(ValueError('original mismatch'))),
              patch.object(qualification, 'recover_and_cleanup') as recovery):
            with self.assertRaisesRegex(ValueError, 'original mismatch'):
                qualification.qualify(self.root / 'workspace', 'image', 'docker', self.root / 'cancel')
        self.assertEqual(sequence, ['cleanup', 'audit'])
        recovery.assert_not_called()
        report = json.loads((self.root / 'workspace/report.json').read_bytes())
        self.assertEqual(report['status'], 'failed')
        self.assertTrue(report['native_cleanup_confirmed'])
        self.assertIn('original mismatch', report['error'])

    def test_budget_requests_durable_cancellation_and_continues_original_settlement(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        marker = self.root / 'cancel.json'
        marker.touch()

        def resume(**kwargs):
            self.assertFalse(kwargs['cancel_event']())
            self.assertFalse(kwargs['cancel_event']())
            return {'evaluation': {'sealed_at': 1}}

        @contextmanager
        def observe(*args):
            yield []

        with (patch.object(qualification, 'resume_local_evaluation', side_effect=resume),
              patch.object(qualification, 'close_observations', observe),
              patch.object(qualification, 'request_local_evaluation_cancel') as cancel):
            with self.assertRaisesRegex(RuntimeError, 'budget or cancellation'):
                qualification.drive(case, marker, float('inf'))
        cancel.assert_called_once_with(state_dir=self.root, run_id='original')

    def test_unsealed_core_retains_containers_under_original_controller_lock(self):
        held = []

        @contextmanager
        def lock(path):
            held.append(path)
            yield
            held.pop()

        def status(**kwargs):
            self.assertEqual(held, [self.root])
            return {'evaluation': {'sealed_at': None}}

        case = {'state': self.root, 'root': self.root, 'run_id': 'original'}
        with (patch.object(qualification, '_controller_lock', lock),
              patch.object(qualification, 'local_evaluation_status', side_effect=status),
              patch.object(qualification, 'clean_submission', side_effect=AssertionError('native cleanup called'))):
            with self.assertRaisesRegex(ValueError, 'containers retained'):
                qualification.cleanup_case(case, require_success=False)
        self.assertFalse(json.loads((self.root / 'native-cleanup.json').read_text())['confirmed'])

    def test_cleanup_lock_failure_never_reaches_native_removal(self):
        with (patch.object(qualification, '_controller_lock', side_effect=ValueError('another controller active')),
              patch.object(qualification, '_cleanup_case_locked') as cleanup):
            with self.assertRaisesRegex(ValueError, 'another controller'):
                qualification.cleanup_case({'state': self.root}, require_success=False)
        cleanup.assert_not_called()


    def test_completed_drive_requires_one_actual_callback_close(self):
        with self.assertRaisesRegex(ValueError, 'exactly one original Callback close'):
            with qualification.close_observations({'run_id': 'original', 'root': self.root}, 'sealed', self.root):
                pass

    def test_sealed_cleanup_reentry_does_not_expect_another_callback_host(self):
        status = {'evaluation': {'sealed_at': 1}}
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        with (patch.object(qualification, 'local_evaluation_status', return_value=status),
              patch.object(qualification, 'resume_local_evaluation') as resume,
              patch.object(qualification, 'close_observations') as observer):
            self.assertEqual(qualification.drive(case, None, 0, cleanup=True), (status, []))
        resume.assert_not_called()
        observer.assert_not_called()
        receipt = json.loads(next((self.root / 'attempts').glob('recovery-*/cleanup-reentry.json')).read_text())
        self.assertFalse(receipt['controller_started'])
        self.assertFalse(receipt['callback_close_expected'])

    def test_close_observation_failure_does_not_skip_independent_cleanup(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        with (patch.object(qualification, 'request_local_evaluation_cancel'),
              patch.object(qualification, 'drive', side_effect=ValueError('Callback close unconfirmed')),
              patch.object(qualification, 'cleanup_case', return_value={'confirmed': True}) as cleanup):
            outcome = qualification.recover_and_cleanup(case, None, 0)
        cleanup.assert_called_once_with(case, require_success=False)
        self.assertEqual(outcome['recovery_errors'], ['ValueError: Callback close unconfirmed'])
        self.assertEqual(outcome['cleanup_errors'], [])
        self.assertTrue(outcome['native_cleanup']['confirmed'])

    def test_failed_core_recovery_and_failed_terminal_audit_both_remain_visible(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        with (patch.object(qualification, 'request_local_evaluation_cancel', side_effect=ValueError('original unavailable')),
              patch.object(qualification, 'cleanup_case', side_effect=ValueError('unsealed retained'))):
            outcome = qualification.recover_and_cleanup(case, None, 0)
        self.assertEqual(outcome['recovery_errors'], ['ValueError: original unavailable'])
        self.assertEqual(outcome['cleanup_errors'], ['ValueError: unsealed retained'])
        self.assertIsNone(outcome['native_cleanup'])


    def fake_close(self, case, *, fail=False):
        host = SimpleNamespace(resolution={'configuration': {'run_id': case['run_id']}})
        def observe(host, original, *, run_id, persist):
            persist({'run_id': run_id, 'stage': 'before'})
            original(host)
            receipt = {'run_id': run_id, 'stage': 'after', 'close_returned': True,
                       'after': {'returncode': 0}, 'classification': 'unconfirmed' if fail else 'operator_close'}
            persist(receipt)
            if fail:
                raise ValueError('original close observation failure')
        def resume(**kwargs):
            qualification.CallbackAdapterHost.close(host)
            return {'evaluation': {'sealed_at': 1}}
        return observe, resume

    def attempt_bytes(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in (self.root / 'attempts').rglob('*.json')}

    def test_two_completed_drives_keep_both_callback_and_completion_histories(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        observe, resume = self.fake_close(case)
        with (patch.object(qualification.CallbackAdapterHost, 'close') as original,
              patch.object(qualification, 'observe_close', side_effect=observe),
              patch.object(qualification, 'resume_local_evaluation', side_effect=resume)):
            qualification.drive(case, None, float('inf'))
            first = self.attempt_bytes()
            qualification.drive(case, None, float('inf'))
        second = self.attempt_bytes()
        self.assertEqual(original.call_count, 2)
        self.assertEqual({key: second[key] for key in first}, first)
        self.assertEqual(len(list((self.root / 'attempts').glob('initial-*/completed.json'))), 2)
        self.assertEqual(len(list((self.root / 'attempts').glob('initial-*/callback-close-0/observation-*.json'))), 4)
        self.assertEqual(len({path.parent.name for path in (self.root / 'attempts').glob('initial-*/completed.json')}), 2)

    def test_failed_close_then_recovery_preserves_failed_receipts_and_first_status(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        observe, resume = self.fake_close(case, fail=True)
        with (patch.object(qualification.CallbackAdapterHost, 'close'),
              patch.object(qualification, 'observe_close', side_effect=observe),
              patch.object(qualification, 'resume_local_evaluation', side_effect=resume)):
            with self.assertRaisesRegex(ValueError, 'original close observation failure'):
                qualification.drive(case, None, float('inf'))
        first = self.attempt_bytes()
        self.assertEqual(len(list((self.root / 'attempts').glob('initial-*/failed.json'))), 1)
        observe, resume = self.fake_close(case)
        with (patch.object(qualification.CallbackAdapterHost, 'close'),
              patch.object(qualification, 'observe_close', side_effect=observe),
              patch.object(qualification, 'local_evaluation_status', return_value={'evaluation': {'sealed_at': None}}),
              patch.object(qualification, 'resume_local_evaluation', side_effect=resume)):
            qualification.drive(case, None, 0, cleanup=True)
        second = self.attempt_bytes()
        self.assertEqual({key: second[key] for key in first}, first)
        self.assertEqual(len(list((self.root / 'attempts').glob('recovery-*/completed.json'))), 1)
        failures = [json.loads(data) for key,data in first.items() if key.endswith('/failed.json')]
        self.assertEqual(failures[0]['close_receipts'][0]['receipt']['classification'], 'unconfirmed')
        self.assertFalse(failures[0]['close_receipts'][0]['normal_return'])

    def test_attempt_collision_and_existing_json_never_replace_evidence(self):
        case = {'state': self.root, 'run_id': 'original', 'root': self.root}
        with patch.object(qualification, 'uuid4', return_value=SimpleNamespace(hex='fixed-identity')):
            first = qualification.new_attempt(case, 'initial')
            saved = (first / 'attempt.json').read_bytes()
            with self.assertRaises(FileExistsError):
                qualification.new_attempt(case, 'initial')
        with self.assertRaises(FileExistsError):
            qualification.write_once_json(first / 'attempt.json', {'replacement': True})
        self.assertEqual((first / 'attempt.json').read_bytes(), saved)

    def test_partial_or_foreign_host_always_reaches_original_close_exactly_once(self):
        values = [SimpleNamespace(), *[SimpleNamespace(resolution=value) for value in
            (None, 'invalid', [], {}, {'configuration': None}, {'configuration': []},
             {'configuration': {'run_id': 'another-run'}})]]
        for host in values:
            with self.subTest(host=host):
                with (patch.object(qualification.CallbackAdapterHost, 'close', return_value='original-result') as original,
                      patch.object(qualification, 'observe_close', side_effect=AssertionError('observer called'))):
                    with self.assertRaisesRegex(ValueError, 'exactly one original Callback close'):
                        with qualification.close_observations({'run_id': 'original'}, 'sealed', self.root):
                            self.assertEqual(qualification.CallbackAdapterHost.close(host), 'original-result')
                    original.assert_called_once_with(host)

    def test_partial_host_original_close_exception_propagates_once(self):
        host = SimpleNamespace()
        with patch.object(qualification.CallbackAdapterHost, 'close', side_effect=RuntimeError('original failure')) as original:
            with self.assertRaisesRegex(RuntimeError, 'original failure'):
                with qualification.close_observations({'run_id': 'original'}, 'sealed', self.root):
                    qualification.CallbackAdapterHost.close(host)
            original.assert_called_once_with(host)


    def test_callback_evidence_mkdir_or_open_failure_still_calls_original_close_once(self):
        from _callback_close_observer import ReceiptPersistenceError, observe_close
        from test_callback_close_observer import fake_host, normal_close, ready
        for operation in ('mkdir', 'open'):
            with self.subTest(operation=operation):
                host = fake_host()
                host.resolution = {'configuration': {'run_id': 'run'}}
                def observe(*args, **kwargs):
                    return observe_close(*args, **kwargs, preconditions=lambda *_: ready())
                failure = OSError('fixture disk failure')
                target = patch.object(Path, operation, side_effect=failure)
                with (patch.object(qualification.CallbackAdapterHost, 'close', side_effect=normal_close) as original,
                      patch.object(qualification, 'observe_close', side_effect=observe), target):
                    with self.assertRaises(ReceiptPersistenceError):
                        with qualification.close_observations({'run_id': 'run'}, 'sealed', self.root):
                            qualification.CallbackAdapterHost.close(host)
                original.assert_called_once_with(host)
                self.assertTrue(host._closed)
                self.assertEqual(host.process.returncode, 71)
                self.assertEqual(host.process.signals, [])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='local-generator-budget-offline-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.observer = monitor.BudgetMonitor(self.root, 'sha256:fixed', '/fixed/docker')
        free = patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=10 * monitor.GIB))
        free.start()
        self.addCleanup(free.stop)

    def journal(self, count=0, name='success', kind='functions'):
        directory = self.root / 'workspace' / name / ('generator' if kind == 'generator' else 'local/providers/functions')
        directory.mkdir(parents=True)
        path = directory / 'execution.sqlite3'
        config = {'config': {'state_dir': str(directory), 'resource_store': str(self.root / 'workspace' / name / 'store'),
                            'image_id': 'sha256:fixed', 'docker_command': '/fixed/docker',
                            'native_engine_reads': True, 'timeout_seconds': 600 if kind == 'generator' else 30}}
        with sqlite3.connect(path) as db:
            db.executescript('CREATE TABLE provider(identity TEXT,config TEXT,endpoint TEXT); CREATE TABLE jobs(submission TEXT);')
            db.execute('INSERT INTO provider VALUES (?,?,NULL)', ('docker-backend-' + name + kind, json.dumps(config)))
            db.executemany('INSERT INTO jobs VALUES (?)', ((str(i),) for i in range(count)))
        return path

    def test_submission_200_is_allowed_201_requests_cleanup(self):
        path = self.journal(200)
        self.observer.sample()
        self.assertFalse((self.root / 'cancel.json').exists())
        with sqlite3.connect(path) as db:
            db.execute('INSERT INTO jobs VALUES (?)', ('201',))
        self.observer.sample()
        self.assertEqual(self.observer.record['cancel_reason'], 'provider_submissions_exceeded_200')

    def test_generator_total_three_allowed_four_requests_cleanup(self):
        self.journal(2, kind='generator')
        path = self.journal(1, name='cancel', kind='generator')
        self.observer.sample()
        self.assertFalse(self.observer.record['cancel_requested'])
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO jobs VALUES ('second')")
        self.observer.sample()
        self.assertEqual(self.observer.record['cancel_reason'], 'generator_submissions_exceeded_3')

    def test_wal_commits_visible_without_writing_or_contacting_docker(self):
        path = self.journal()
        with sqlite3.connect(path) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute("INSERT INTO jobs VALUES ('original-wal')")
            writer.commit()
            with patch('subprocess.Popen', side_effect=AssertionError('Docker contacted')):
                self.observer.sample()
        self.assertEqual(self.observer.record['submissions'], 1)

    def test_wrong_scope_identity_and_history_decrease_fail_closed(self):
        path = self.journal(2)
        self.observer.sample()
        with sqlite3.connect(path) as db:
            db.execute("UPDATE provider SET identity='docker-backend-other'")
        with self.assertRaisesRegex(ValueError, 'authority changed'):
            self.observer.sample()
        with sqlite3.connect(path) as db:
            db.execute("UPDATE provider SET identity='docker-backend-successfunctions'")
            db.execute('DELETE FROM jobs')
        with self.assertRaisesRegex(ValueError, 'history decreased'):
            self.observer.sample()

    def test_disappeared_or_symlink_journal_is_rejected(self):
        path = self.journal(1)
        self.observer.sample()
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'disappeared'):
            self.observer.sample()
        path.symlink_to(self.root / 'foreign')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.observer.sample()

    def test_disk_gates_and_observer_failure_request_original_cleanup(self):
        with patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=8 * monitor.GIB - 1)):
            with self.assertRaises(RuntimeError):
                monitor.disk_gate(self.root)
        with patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=5 * monitor.GIB - 1)):
            self.observer.sample()
        self.assertEqual(self.observer.record['cancel_reason'], 'disk_reserve_below_5_GiB')
        original = (self.root / 'cancel.json').read_bytes()
        self.observer.stop_event = SimpleNamespace(wait=lambda interval: False)
        with patch.object(self.observer, 'sample', side_effect=ValueError('read failure')):
            self.observer.loop()
        self.assertEqual(self.observer.record['cancel_reason'], 'budget_monitor_observation_failed')
        self.assertEqual((self.root / 'cancel.json').read_bytes(), original)

    def test_initializing_journal_grace_is_bounded(self):
        path = self.root / 'workspace/success/generator/execution.sqlite3'
        path.parent.mkdir(parents=True)
        path.touch()
        with patch.object(monitor.time, 'monotonic', return_value=1):
            self.observer.sample()
        with patch.object(monitor.time, 'monotonic', return_value=11):
            with self.assertRaises(sqlite3.OperationalError):
                self.observer.sample()


if __name__ == '__main__':
    unittest.main()
