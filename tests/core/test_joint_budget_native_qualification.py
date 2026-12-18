"""Offline qualification authoring and pure CLI audit counterexamples."""
import base64
from contextlib import contextmanager, ExitStack, nullcontext
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import sys
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import _joint_budget_native_qualification as qualification
import _joint_budget_native_budget as monitor
from _joint_budget_native_audit import audit_cli_execution
from _native_lifecycle_audit import expected_intent
from test_native_lifecycle_audit import function_evidence
from optpilot._content_identity import request_digest
from optpilot.definition_store import read_definition
from optpilot.evaluation_preflight import preflight_evaluation


def cli_evidence(recovered=False):
    """Explicit synthetic audit input, never written into provider/Core ledgers."""
    value = function_evidence(recovered=True)
    del value['kind']
    identity = value['job']['data']['container_id']
    request = value['job']['request']
    request['execution_count_limits'] = {'admission': 1, 'hard': 1}
    value['provider']['config']['config']['meter_execution_count'] = True
    receipt = {'returncode': 0, 'stdout_base64': base64.b64encode((identity + '\n').encode()).decode(),
               'stderr_base64': '', 'stderr_bytes': 0}
    for row in value['evidence']:
        if row['kind'] == 'inspection':
            row['value']['Config']['Labels']['optpilot.request'] = request_digest(request)
        if row['kind'] == 'start_receipt':
            row['value'] = deepcopy(receipt)
    for native in (value['job']['data']['native'], value['cleanup']['native_before'], value['cleanup']['native_terminal']):
        native['Config']['Labels']['optpilot.request'] = request_digest(request)
    intent = expected_intent(value['provider'], value['job'])
    value['evidence'][0]['value'] = intent
    if recovered:
        value['evidence'][2]['value']['intent_digest'] = request_digest(intent)
        value['evidence'][2]['value']['inspection_digest'] = request_digest(value['evidence'][1]['value'])
    else:
        value['evidence'][2]['kind'] = 'create_receipt'
        value['evidence'][2]['value'] = deepcopy(receipt)
    value['job']['data']['result']['usage'] = [{
        'cost_id': value['provider']['identity'] + ':' + identity + ':docker_execution_count',
        'meter': 'docker_execution_count', 'amount': 1, 'record_ids': []}]
    value['execution']['request'] = deepcopy(request)
    value['execution']['result'] = deepcopy(value['job']['data']['result'])
    return value


class JointNativeOfflineTests(unittest.TestCase):
    def test_exact_decimal_count_report_serializes_without_rounding(self):
        original = {'amount': Decimal('7'), 'unit': 'executions', 'pending_cost_ids': []}
        result = qualification.exact_count_report(original)
        self.assertEqual(type(result['amount']), int)
        self.assertEqual(type(original['amount']), Decimal)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'business-result.json'
            qualification.write_json(path, {'usage': result})
            self.assertEqual(json.loads(path.read_text())['usage']['amount'], 7)
            self.assertFalse(path.with_name(path.name + '.tmp').exists())
        for amount in (Decimal('7.1'), Decimal('NaN'), Decimal('Infinity'), Decimal('8'), 7.0, True):
            with self.subTest(amount=str(amount)), self.assertRaises(ValueError):
                qualification.exact_count_report({**original, 'amount': amount})

    @contextmanager
    def cleanup_fixture(self, root, *, foreign=False):
        """Script only provider/Core read boundaries, never native observations."""
        held, executions, providers, authorities = set(), {}, {}, {}
        core = root / 'core.sqlite3'
        with sqlite3.connect(core) as db:
            db.execute('CREATE TABLE evaluation_executions(execution_id TEXT,backend_id TEXT,submission_id TEXT)')

        @contextmanager
        def connect(path):
            with sqlite3.connect(path) as db:
                yield db

        for kind, submissions in [('simulation', ['first', 'second']), ('functions', ['third'])]:
            path = root / (kind + '.sqlite3')
            jobs = {}
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE jobs(submission TEXT)')
                db.executemany('INSERT INTO jobs VALUES (?)', [(name,) for name in submissions])
            for index, submission in enumerate(submissions):
                identity = str(index + 1) * 64
                state = {'status': 'succeeded', 'uncertainty': False, 'backend_execution_id': identity}
                jobs[submission] = {'container_id': identity, 'request': {'original': submission}, 'status': state}
                execution = {'execution_id': kind + submission, 'backend_id': kind, 'submission_id': submission,
                    'backend_execution_id': identity, 'state': state, 'request': {'original': submission},
                    'cause_journal_id': None, 'links': 'foreign' if foreign and submission == 'first' else 'original'}
                executions[execution['execution_id']] = execution
                with sqlite3.connect(core) as db:
                    db.execute('INSERT INTO evaluation_executions VALUES (?,?,?)',
                        (execution['execution_id'], kind, submission))

            @contextmanager
            def lock(submission, kind=kind):
                self.assertNotIn((kind, submission), held)
                held.add((kind, submission))
                try:
                    yield
                finally:
                    held.remove((kind, submission))

            def read(submission, kind=kind, jobs=jobs):
                self.assertIn((kind, submission), held)
                return deepcopy(jobs[submission])

            providers[kind] = SimpleNamespace(backend_id=kind, journal=SimpleNamespace(
                database=lambda path=path: connect(path), lock=lock, read=read))
            authorities[kind] = Mock()
        procedure_path = root / 'procedure.sqlite3'
        with sqlite3.connect(procedure_path) as db:
            db.execute('CREATE TABLE runs(submission TEXT,native_id TEXT)')
        providers['procedure'] = SimpleNamespace(store=SimpleNamespace(database=lambda: connect(procedure_path)))
        case = {'root': root, 'state': root, 'store': core, 'run_id': 'original',
                'providers': providers, 'authorities': authorities}
        with ExitStack() as stack:
            stack.enter_context(patch.object(qualification, '_controller_lock', side_effect=lambda _: nullcontext()))
            stack.enter_context(patch.object(qualification, 'local_evaluation_status', return_value={'evaluation': {'sealed_at': 1}}))
            stack.enter_context(patch.object(qualification, 'read_database', side_effect=connect))
            stack.enter_context(patch.object(qualification, '_read_execution', side_effect=lambda db, identity: deepcopy(executions[identity])))
            stack.enter_context(patch.object(qualification, '_owner', side_effect=lambda db, links, *args: (None, links)))
            yield case, held, authorities

    def test_author_is_single_value_joint_scope_without_process_or_socket(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch('subprocess.Popen', side_effect=AssertionError('process forbidden')), \
                patch('socket.socket', side_effect=AssertionError('socket forbidden')):
            case = qualification.author(Path(temporary) / 'case', 'sha256:' + '1' * 64, sys.executable)
            result = preflight_evaluation(case['store'], case['evaluation_ref'], case['runtime'], profile='batch', environment='job_shop')
            self.assertTrue(result['validation']['valid'], result)
            self.assertTrue(result['support']['valid'], result)
            document = read_definition(case['store'], case['evaluation_ref'])['document']['spec']
            self.assertEqual(set(document['participants']), {'shortest_first'})
            self.assertEqual(document['budget']['limits'], [
                {'meter': 'docker_execution_count', 'limit': 7, 'enforcement': mode} for mode in ('admission', 'hard')])
            self.assertEqual(document['report'], {})
            self.assertTrue(case['deployment']['functions']['meterExecutionCount'])
            self.assertFalse(case['state'].exists())
            compile((case['root'] / 'procedure/procedure.py').read_text(), 'joint-procedure.py', 'exec')
        self.assertEqual(qualification.plan()['supervisor_seconds'], 300)
        self.assertEqual(qualification.plan()['qualification_seconds'], 180)

    def test_cli_direct_and_recovered_paths_are_pure_and_not_http_receipts(self):
        for recovered in (False, True):
            with self.subTest(recovered=recovered), patch('socket.socket', side_effect=AssertionError('socket forbidden')):
                inputs = cli_evidence(recovered)
                original = deepcopy(inputs)
                result = audit_cli_execution(**inputs)
                self.assertEqual(result['path'], 'recovered_cli_create' if recovered else 'direct_cli')
                self.assertEqual(inputs, original)
                self.assertNotIn('http_create_status', result)

    def test_foreign_cleanup_bad_count_or_receipts_fail_closed(self):
        changes = [lambda value: value['cleanup']['removal']['args'].__setitem__(-1, 'b' * 64),
                   lambda value: value['execution'].__setitem__('evaluation_owner', 'foreign'),
                   lambda value: value['job']['data']['result']['usage'][0].__setitem__('amount', 2),
                   lambda value: value['job']['request'].__setitem__('execution_count_limits', {'hard': 2}),
                   lambda value: value['evidence'][3].__setitem__('value', {'transport': 'docker_engine', 'http_status': 204}),
                   lambda value: value['evidence'][0]['value'].__setitem__('endpoint', {})]
        for change in changes:
            inputs = cli_evidence()
            change(inputs)
            with self.assertRaises((ValueError, KeyError)):
                audit_cli_execution(**inputs)

    def test_pause_waits_for_original_effect_and_deadline_uses_cancel_not_controller_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            case = {'root': root, 'state': root, 'run_id': 'original'}
            identity = {'original': True}
            status = {'evaluation': {'sealed_at': None}, 'cancel': {'requested_at': None}}
            def pause(**kwargs):
                self.assertFalse(kwargs['cancel_event']())
                self.assertTrue(kwargs['cancel_event']())
                return status
            with patch.object(qualification, 'simulation_identity', side_effect=[None, identity]), \
                    patch.object(qualification, 'resume_local_evaluation', side_effect=pause):
                self.assertEqual(qualification.drive(case, root / 'cancel', float('inf'), pause=True), identity)
            def cancel(**kwargs):
                self.assertFalse(kwargs['cancel_event']())
                self.assertFalse(kwargs['cancel_event']())
                return {'evaluation': {'sealed_at': 1}}
            with patch.object(qualification, 'resume_local_evaluation', side_effect=cancel), \
                    patch.object(qualification, 'request_local_evaluation_cancel') as requested:
                with self.assertRaisesRegex(ValueError, 'window'):
                    qualification.drive(case, root / 'cancel', 0)
            requested.assert_called_once_with(state_dir=root, run_id='original')

    def test_disk_and_exact_provider_observer_cancel_without_native_calls(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch('subprocess.Popen', side_effect=AssertionError('process forbidden')), \
                patch('socket.socket', side_effect=AssertionError('socket forbidden')):
            root = Path(temporary).resolve()
            observer = monitor.Monitor(root)
            with patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=8 * 1024**3 - 1)):
                with self.assertRaises(RuntimeError):
                    monitor.disk_gate(root)
            case = root / 'workspace/case'
            directory = case / 'simulation'
            directory.mkdir(parents=True)
            with sqlite3.connect(directory / 'execution.sqlite3') as db:
                db.executescript('CREATE TABLE provider(identity TEXT,config TEXT); CREATE TABLE jobs(submission TEXT);')
                db.execute('INSERT INTO provider VALUES (?,?)', ('sim', json.dumps({'config': {
                    'state_dir': str(directory), 'resource_store': str(case / 'store')}})))
                db.executemany('INSERT INTO jobs VALUES (?)', [(str(index),) for index in range(10)])
            with patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=6 * 1024**3)):
                observer.sample()
                self.assertFalse(observer.record['cancel_requested'])
                with sqlite3.connect(directory / 'execution.sqlite3') as db:
                    db.execute('INSERT INTO jobs VALUES (?)', ('eleventh',))
                observer.sample()
                self.assertTrue(observer.record['cancel_requested'])
            self.assertTrue((root / 'cancel.json').is_file())
            self.assertFalse(observer.record['docker_contacted'])
        with tempfile.TemporaryDirectory() as temporary:
            observer = monitor.Monitor(Path(temporary).resolve())
            with patch.object(monitor.shutil, 'disk_usage', return_value=SimpleNamespace(free=5 * 1024**3 - 1)):
                observer.sample()
            self.assertTrue(observer.record['cancel_requested'])

    def test_foreign_owner_rejected_under_submission_lock_before_native_contact(self):
        with tempfile.TemporaryDirectory() as temporary, self.cleanup_fixture(Path(temporary), foreign=True) as (case, held, authorities):
            # Use the real existing clean_submission guard for the foreign row;
            # other rows have a controlled validation-only no-native stand-in.
            real_clean = qualification.clean_submission

            def clean(backend, kind, submission, authority, item, persist, core_state, **kwargs):
                if submission == 'first':
                    return real_clean(backend, kind, submission, authority, item, persist, core_state, **kwargs)
                with backend.journal.lock(submission):
                    state = core_state()
                    item.update(container_id=state['backend_execution_id'], confirmed_absent=True)

            with patch.object(qualification, 'clean_submission', side_effect=clean), \
                    patch.object(qualification, 'verify_final_inventory', return_value={'offline': True}):
                result = qualification.cleanup_and_audit(case, passing=False)
            self.assertFalse(result['confirmed'])
            self.assertIn('ownership differs', result['errors'][0])
            self.assertEqual([item['submission_id'] for item in result['containers']], ['first', 'second', 'third'])
            for authority in authorities.values():
                authority.check.assert_not_called()
                authority.command.assert_not_called()
            self.assertEqual(held, set())

    def test_failed_item_and_inventory_do_not_skip_later_provider_resources(self):
        with tempfile.TemporaryDirectory() as temporary, self.cleanup_fixture(Path(temporary)) as (case, held, authorities):
            visited = []

            def clean(backend, kind, submission, authority, item, persist, core_state, **kwargs):
                visited.append(submission)
                with backend.journal.lock(submission):
                    state = core_state()
                    if submission == 'first':
                        raise ValueError('first item remains unconfirmed')
                    item.update(container_id=state['backend_execution_id'], confirmed_absent=True)

            with patch.object(qualification, 'clean_submission', side_effect=clean), \
                    patch.object(qualification, 'verify_final_inventory', side_effect=[ValueError('simulation inventory unavailable'), {'offline': True}]):
                result = qualification.cleanup_and_audit(case, passing=False)
            self.assertEqual(visited, ['first', 'second', 'third'])
            self.assertFalse(result['confirmed'])
            self.assertEqual(len(result['errors']), 2)
            self.assertTrue(result['containers'][-1]['confirmed_absent'])
            self.assertEqual(held, set())


if __name__ == '__main__':
    unittest.main()
