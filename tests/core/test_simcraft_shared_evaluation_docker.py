"""Opt-in shared SimCraft measurements with real isolated Candidate/Function jobs.

Run with OPTPILOT_TEST_DOCKER=1, OPTPILOT_TEST_SIMCRAFT_PYTHON pointing to the
already installed pinned SDK, and OPTPILOT_TEST_DOCKER_IMAGE=<immutable ID>.
No image/SDK download is performed. The native workspace is retained on failure,
and on success when OPTPILOT_KEEP_INTERACTION_TESTS=1; report.json and
native-cleanup.json contain the original evidence identities.
Set OPTPILOT_TEST_SIMCRAFT_FACTORY=1 to run the same qualification against an
independently hosted SimCraft factory over its private POSIX socket.
"""

from copy import deepcopy
import io
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from _native_lifecycle_audit import audit_execution, one, provider_snapshot, require
from _simcraft_shared_docker_fixture import (
    ATTACK_HANDLE, ATTACK_MEASUREMENT, CANDIDATE, EXAMPLE, EXPECTED, INITIAL_SCHEMA,
    PROCEDURE, SCORE, document, register_fixture,
)
from _simcraft_shared_native_guard import (
    DockerAuthority, check_cancel, clean_submission, may_remove_workspace, supervise, verify_final_inventory, write_json,
)
from _simcraft_shared_evidence import verify_measurement_evidence
from optpilot._batch_support import require_interaction_support
from optpilot._evaluation_executions import _owner, _read_execution
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_results import read_score
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database, read_database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_store import read_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend
from optpilot.sdk.candidate import Channel
from optpilot.sdk.candidate_protocol import encode_candidate_envelope

SDK_PYTHON = os.environ.get('OPTPILOT_TEST_SIMCRAFT_PYTHON')
IMAGE = os.environ.get('OPTPILOT_TEST_DOCKER_IMAGE')
FACTORY = os.environ.get("OPTPILOT_TEST_SIMCRAFT_FACTORY") == "1"
TERMINAL = {'succeeded', 'failed', 'cancelled', 'rejected'}


def verify_shared_lifecycle(*, kind, execution, job, evidence, **inputs):
    """Require current-run authority even when a direct create reply survived."""
    require(execution['request'] == job['request'] and execution['result'] == job['data']['result'],
            'Original Core and provider requests or results differ')
    if kind == 'functions':
        one([entry for entry in evidence if entry['kind'] == 'create_intent'],
            'Original Function create intent is missing or ambiguous')
    audit = audit_execution(kind=kind, execution=execution, job=job, evidence=evidence, **inputs)
    require(audit['status'] == 'passed', f'Incomplete original lifecycle evidence: {audit}')
    return audit


def observe_callback_eof(process, path):
    """Save the actual child exit independently from later provider audits."""
    receipt = {'pid': process.pid, 'before_eof': process.poll(), 'stdin_closed': process.stdin.closed}
    write_json(path, receipt)
    require(receipt['before_eof'] is None and not receipt['stdin_closed'], 'Callback already closed before EOF')
    process.stdin.close()
    receipt['stdin_closed'] = process.stdin.closed
    write_json(path, receipt)
    receipt['exit_code'] = process.wait(timeout=10)
    write_json(path, receipt)
    require(receipt['stdin_closed'] and receipt['exit_code'] == 0, 'Callback did not exit normally on EOF')
    return receipt


def function_namespace(source, name):
    scope = {'__name__': 'fixture_program'}
    exec(compile(source, name, 'exec'), scope)
    return scope


class SharedDockerFixtureOfflineTests(unittest.TestCase):
    """Exercise real wire encoding, authored scoring and definition validation offline."""

    def test_shared_lifecycle_requires_bound_create_and_successful_reconciliation(self):
        from test_native_lifecycle_audit import function_evidence
        for recovered in (True, False):
            inputs = function_evidence(recovered=recovered)
            inputs['execution'].update(request=deepcopy(inputs['job']['request']),
                                       result=deepcopy(inputs['job']['data']['result']))
            if recovered:
                audit = verify_shared_lifecycle(**inputs)
                self.assertEqual(audit['path'], 'recovered_engine')
                self.assertIsNone(audit['http_create_status'])
                inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] != 'create_reconciled']
                with self.assertRaisesRegex(ValueError, 'Incomplete original lifecycle'):
                    verify_shared_lifecycle(**inputs)
            inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] != 'create_intent']
            with self.assertRaisesRegex(ValueError, 'create intent'):
                verify_shared_lifecycle(**inputs)

    def test_shared_lifecycle_checks_direct_intent_and_core_request_and_result(self):
        from test_native_lifecycle_audit import expected_intent, function_evidence
        inputs = function_evidence()
        inputs['execution'].update(request=deepcopy(inputs['job']['request']),
                                   result=deepcopy(inputs['job']['data']['result']))
        inputs['evidence'].insert(0, {'sequence': 0, 'observed_at': 0., 'kind': 'create_intent',
            'submission': inputs['job']['submission'], 'value': expected_intent(inputs['provider'], inputs['job'])})
        self.assertEqual(verify_shared_lifecycle(**inputs)['path'], 'direct_engine')
        for field in ('request', 'result'):
            changed = deepcopy(inputs)
            changed['execution'][field] = {}
            with self.assertRaisesRegex(ValueError, 'requests or results'):
                verify_shared_lifecycle(**changed)
        inputs['evidence'][0]['value']['name'] = 'foreign'
        with self.assertRaisesRegex(ValueError, 'intent authority'):
            verify_shared_lifecycle(**inputs)

    def test_callback_eof_persists_distinct_success_and_failure_observations(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'callback-eof.json'
            for code in (0, 71):
                process = SimpleNamespace(pid=1, stdin=io.BytesIO(), poll=lambda: None)
                def wait(timeout):
                    self.assertEqual(timeout, 10)
                    self.assertTrue(process.stdin.closed)
                    before_wait = json.loads(path.read_text())
                    self.assertTrue(before_wait['stdin_closed'])
                    self.assertNotIn('exit_code', before_wait)
                    return code
                process.wait = wait
                if code:
                    with self.assertRaisesRegex(ValueError, 'exit normally'):
                        observe_callback_eof(process, path)
                else:
                    self.assertEqual(observe_callback_eof(process, path)['exit_code'], 0)
                self.assertEqual(json.loads(path.read_text())['exit_code'], code)
            process.poll = lambda: 0
            with self.assertRaisesRegex(ValueError, 'already closed'):
                observe_callback_eof(process, path)
            self.assertNotIn('exit_code', json.loads(path.read_text()))

    def test_candidate_waits_for_both_original_rejections_before_legal_outputs(self):
        messages = [
            {'type': 'program_started', 'program_run_id': 'actor', 'role': 'candidate', 'options': {'foreign': {
                'measurement_id': 'foreign-measurement', 'reply_handle': 'foreign-handle'}}},
            {'type': 'measurement_started', 'measurement_id': 'own-measurement', 'decisions': ['capacity'], 'context': {}},
            {'type': 'observation', 'measurement_id': 'own-measurement', 'decision': 'capacity',
             'operation': 'choose_capacity', 'observation_id': 'observation-1', 'phase': 'initial',
             'available': True, 'data': {}, 'reply_handle': 'own-handle-1'},
            {'type': 'submission_received', 'measurement_id': 'own-measurement', 'submission_id': ATTACK_HANDLE, 'call_id': 'denied-call'},
            {'type': 'call_feedback', 'measurement_id': 'own-measurement', 'call_id': 'denied-call',
             'category': 'status', 'status': 'rejected', 'uncertainty': False, 'result_status': 'unavailable'},
            {'type': 'interface_error', 'related_message_id': ATTACK_MEASUREMENT, 'code': 'forbidden'},
            {'type': 'observation', 'measurement_id': 'own-measurement', 'decision': 'capacity',
             'operation': 'choose_capacity', 'observation_id': 'observation-2', 'phase': 'initial',
             'available': True, 'data': {}, 'reply_handle': 'own-handle-2'},
            {'type': 'measurement_ended', 'measurement_id': 'own-measurement', 'reason': 'procedure'},
        ]
        lines = [encode_candidate_envelope({'message_id': f'input-{index}', 'sequence': index, 'payload': payload},
                                          direction='outbound') + b'\n' for index, payload in enumerate(messages, 1)]
        output = io.BytesIO()

        class ObservedInput(io.BytesIO):
            def readline(inner, limit=-1):
                if inner.tell() == sum(map(len, lines[:5])):
                    # The handle denial alone must not release legal responses.
                    self.assertEqual(len(output.getvalue().splitlines()), 2)
                return super().readline(limit)

        with tempfile.TemporaryDirectory() as temporary:
            channel = Channel(Path(temporary) / 'candidate.sqlite3', stdin=ObservedInput(b''.join(lines)), stdout=output)
            function_namespace(CANDIDATE, 'shared_candidate.py')['run'](channel)
        actual = [json.loads(line)['payload'] for line in output.getvalue().splitlines()]
        self.assertEqual([item['submission_id'] for item in actual],
                         [ATTACK_HANDLE, ATTACK_MEASUREMENT, 'legitimate-1', 'legitimate-2'])
        self.assertEqual([(item['measurement_id'], item['reply_handle']) for item in actual[:2]],
                         [('own-measurement', 'foreign-handle'), ('foreign-measurement', 'own-handle-1')])
        self.assertEqual([item['value'] for item in actual[2:]], [1, 2])

    def score_sample(self, ticks=(1, 2)):
        rows = [{'record_id': 'record-' + str(index), 'message_id': 'message-' + str(index),
                 'position': index, 'sequence': index, 'system_time': tick,
                 'sender_id': 'own-stream', 'system_id': 'shared-system',
                 'payload': {'type': 'event', 'event': 'queue_tick', 'data': EXPECTED['owner']}}
                for index, tick in zip((11, 12), ticks)]
        return {'context': {'interval': {'start': {'position': 10, 'system_time': None},
                                        'end': {'position': 13, 'system_time': None}}},
                'sources': {'history': {'available': True, 'value': rows}}}

    def test_score_accepts_position_cut_with_absent_end_clock(self):
        score = function_namespace(SCORE, 'shared_score.py')['score']
        for ticks in ((1, 2), (3, 4)):
            sample = self.score_sample(ticks)
            self.assertEqual(score({'samples': [sample]}), EXPECTED['owner'])
            self.assertIsNone(sample['context']['interval']['end']['system_time'])

    def test_score_rejects_foreign_interval_or_connection_records(self):
        score = function_namespace(SCORE, 'shared_score.py')['score']
        for field, value in [('position', 10), ('position', 14), ('position', True),
                             ('sender_id', 'foreign-stream'), ('system_id', 'foreign-system'),
                             ('record_id', 'record-12'), ('message_id', 'message-12'),
                             ('sequence', 12), ('system_time', 0), ('system_time', True)]:
            with self.subTest(field=field, value=value):
                invalid = self.score_sample()
                invalid['sources']['history']['value'][0][field] = value
                with self.assertRaises(ValueError):
                    score({'samples': [invalid]})

    def test_score_rejects_missing_extra_reversed_or_unrelated_events(self):
        score = function_namespace(SCORE, 'shared_score.py')['score']
        rows = self.score_sample()['sources']['history']['value']
        for history in ([], rows[:1], rows + [rows[0]], list(reversed(rows))):
            invalid = self.score_sample()
            invalid['sources']['history']['value'] = history
            with self.assertRaises(ValueError):
                score({'samples': [invalid]})
        for key, value in [('event', 'other_event'), ('type', 'request_closed'),
                           ('data', {'completed': True, 'backlog': 3, 'waiting': 8})]:
            invalid = self.score_sample()
            invalid['sources']['history']['value'][0]['payload'][key] = value
            with self.assertRaises(ValueError):
                score({'samples': [invalid]})

    def test_required_milestone_fails_immediately_after_sealed_run(self):
        from types import SimpleNamespace
        qualification = _NativeSharedQualification('qualify')
        qualification.cancel_path = None
        qualification.root = Path('/offline/shared-fixture')
        runner = SimpleNamespace(run_id='owner', step=lambda: {'run': {'sealed_at': 1}, 'blockers': []})
        with self.assertRaisesRegex(AssertionError, 'sealed before the required fixture milestone'):
            qualification.step_until(runner, lambda state: None)

    def test_frozen_definitions_register_without_docker_or_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = register_fixture(Path(temporary), sdk_python=sys.executable)
            owner = fixture['evaluation']('owner')
            foreign = {'measurement_id': 'original-measurement', 'reply_handle': 'original-handle'}
            peer = fixture['evaluation']('peer', foreign=foreign, system_id='original-system')
            for name, authored in [('owner', owner), ('peer', peer)]:
                evaluation = read_definition(fixture['store'], authored['evaluation'])['document']['spec']
                self.assertEqual(evaluation['participants'], {'controller': authored['candidate']})
                backend = CandidateDockerBackend(Path(temporary) / name / 'candidate',
                    resource_store=fixture['store'], image_id='sha256:' + '0' * 64, docker_command=sys.executable)
                runtime = document('RuntimeSettings', {'backends': {'candidate': backend.binding(fixture['store'])},
                    'participants': {'controller': {'candidate': 'candidate'}}})
                require_interaction_support(fixture['store'], authored['evaluation'], runtime, shared_callback=name == 'peer')
                self.assertEqual(evaluation['procedure_options']['ticks'], [1, 2] if name == 'owner' else [3, 4])
                candidate = read_definition(fixture['store'], authored['candidate'])['document']['spec']
                binding = candidate['implementations'][0]['bindings']['controller']
                self.assertEqual(binding['options']['foreign'], None if name == 'owner' else foreign)
            self.assertNotEqual(owner['candidate'], peer['candidate'])
            task = read_definition(fixture['store'], fixture['task'])['document']['spec']
            self.assertNotIn('stop', task)
            self.assertEqual(task['score']['sources']['history']['window'], 'measurement')
            for name, source in [('candidate', CANDIDATE), ('procedure', PROCEDURE), ('score', SCORE)]:
                compile(source, name, 'exec')


@unittest.skipUnless(os.name == 'posix' and os.environ.get('OPTPILOT_TEST_DOCKER') == '1'
                     and SDK_PYTHON and IMAGE, 'Set POSIX, OPTPILOT_TEST_DOCKER=1, pinned SimCraft Python and local immutable Docker image.')
class SimCraftSharedEvaluationDockerTests(unittest.TestCase):
    def test_two_native_measurements_reject_foreign_authority_and_seal(self):
        if not Path(SDK_PYTHON).is_file():
            self.skipTest('Configured pinned SimCraft interpreter is unavailable; no dependencies downloaded.')
        self.assertRegex(IMAGE, r'^sha256:[0-9a-f]{64}$')
        environment = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1',
                       'PYTHONPATH': os.pathsep.join([str(EXAMPLE.parents[1] / 'src'), str(Path(__file__).parent)])}
        probe = subprocess.run([SDK_PYTHON, '-B', '-c',
            "import importlib.metadata,runpy,sys; "
            "runpy.run_path(sys.argv[1])['installed_sdk']()", str(EXAMPLE / 'simulation/worker.py')],
            env=environment, capture_output=True, text=True, timeout=30)
        if probe.returncode and 'Install simcraft-worlds==' in probe.stderr:
            self.skipTest('Pinned SimCraft SDK is not installed in the configured interpreter; no download attempted.')
        self.assertEqual(probe.returncode, 0, probe.stderr)
        supervision = Path(tempfile.mkdtemp(prefix='optpilot-shared-supervisor-', dir='/tmp' if FACTORY else None))
        print('Shared native supervisor evidence: ' + str(supervision), flush=True)
        supervise([SDK_PYTHON, '-B', str(Path(__file__).resolve()), '_qualify'], environment, supervision)
        if os.environ.get('OPTPILOT_KEEP_INTERACTION_TESTS') != '1':
            shutil.rmtree(supervision)


class _NativeSharedQualification(unittest.TestCase):
    def qualify(self):
        configured_root = os.environ.get('OPTPILOT_SHARED_NATIVE_ROOT')
        self.root = Path(configured_root) if configured_root else Path(tempfile.mkdtemp(prefix='optpilot-shared-native-'))
        if configured_root:
            self.root.mkdir(mode=0o700)
        cancel = os.environ.get('OPTPILOT_SHARED_NATIVE_CANCEL')
        self.cancel_path = Path(cancel) if cancel else None
        self.store = self.root / 'ledger'
        self.runners, self.providers, self.authorities = {}, {}, {}
        self.native_cleanup_complete = False
        self.qualification_passed = False
        self.cleanup_receipt = {'confirmed': False, 'containers': [], 'procedures': [], 'errors': []}
        self.cleanup_attempts = 0
        self.factory = None
        self.addCleanup(self.cleanup)
        print('Shared native evidence: ' + str(self.root), flush=True)
        check_cancel(self.cancel_path)
        registration = None
        if FACTORY:
            from optpilot.simcraft_service import register_service

            registration = register_service(EXAMPLE / 'simulation', self.store, self.root / 'factory',
                                            name='shared-docker')
            self.factory = subprocess.Popen(registration["service_command"], stdout=subprocess.PIPE, text=True)
            self.assertTrue(select.select([self.factory.stdout], [], [], 15)[0])
            self.assertEqual(self.factory.stdout.readline().strip(), "ready")
        self.fixture = register_fixture(self.root, sdk_python=sys.executable, factory=registration)
        owner_spec = self.fixture['evaluation']('owner')
        owner = self.open_runner('owner', owner_spec)
        self.step_until(owner, lambda state: state if (self.root / 'owner-ready').is_file() else None)
        with database(self.store) as db:
            measurement = dict(db.execute("SELECT * FROM evaluation_measurements WHERE evaluation_run_id='owner'").fetchone())
            connection = dict(db.execute("SELECT * FROM evaluation_connections WHERE evaluation_run_id='owner'").fetchone())
            handle = dict(db.execute("SELECT * FROM evaluation_reply_handles WHERE measurement_id=? ORDER BY issued_at LIMIT 1",
                                     (measurement['measurement_id'],)).fetchone())
        self.assertEqual(measurement['status'], 'completed')
        foreign = {'measurement_id': measurement['measurement_id'], 'reply_handle': handle['handle']}
        write_json(self.root / 'foreign-authority.json', {'source': 'original owner measurement and reply-handle ledger rows',
                   'measurement': measurement, 'handle': handle, 'injected_as_frozen_peer_candidate_options': foreign})
        peer_spec = self.fixture['evaluation']('peer', foreign=foreign, system_id=connection['system_id'])
        peer = self.open_runner('peer', peer_spec, shared_host=owner.host)
        peer_result = self.step_until(peer, self.when_sealed)
        with database(self.store) as db:
            rows = {row['evaluation_run_id']: dict(row) for row in db.execute('SELECT * FROM evaluation_connections')}
        self.assertIsNotNone(rows['peer']['disconnected_at'])
        self.assertIsNone(rows['peer']['termination_confirmed_at'])
        self.assertIsNone(rows['owner']['termination_confirmed_at'])
        peer.close()
        (self.root / 'peer-released').touch(exist_ok=False)
        owner_result = self.step_until(owner, self.when_sealed)
        report = self.assert_results(owner_result, peer_result, foreign)
        callback = observe_callback_eof(owner.host.process, self.root / 'callback-eof.json')
        provider_db = owner.host.state_dir / 'provider/callback.sqlite3'
        if FACTORY:
            self.assertIsNone(self.factory.poll())
            self.assertFalse(provider_db.exists())
            provider_db = self.root / 'factory/provider/callback.sqlite3'
        with sqlite3.connect(provider_db.as_uri() + '?mode=ro', uri=True) as db:
            state, = db.execute('SELECT state FROM models').fetchone()
            state = json.loads(state)
            replies = [s["reply"] for s in state["steps"] if "reply" in s] if FACTORY else state["responses"]
            self.assertEqual(replies, [1, 2, 1, 2])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM calls').fetchone()[0], 4)
            self.assertEqual(db.execute('SELECT state,reason FROM native_requests').fetchall(), [('closed', 'answered')] * 4)
        if FACTORY:
            report["factory"] = {"survived_relay_eof": True, "clock": state["clock"],
                                 "shutdown": self.stop_factory()}
        report.update(status='business_passed_cleanup_and_audit_pending', workspace=str(self.root), image=IMAGE,
                      callback={**callback, 'responses': [1, 2, 1, 2], 'native_calls': 4})
        write_json(self.root / 'report.json', report)
        self.cleanup_native(require_success=True)
        self.native_cleanup_complete = True
        self.assert_lifecycles(report['native_executions'])
        report['status'] = 'passed'
        report['native_cleanup'] = self.cleanup_receipt
        write_json(self.root / 'report.json', report)
        check_cancel(self.cancel_path)
        self.qualification_passed = True

    def open_runner(self, name, authored, shared_host=None):
        check_cancel(self.cancel_path)
        candidate = CandidateDockerBackend(self.root / name / 'candidate', resource_store=self.store,
            image_id=IMAGE, timeout_seconds=1200, native_engine_reads=True)
        functions = DockerExecutionBackend(self.root / name / 'functions', resource_store=self.store,
            image_id=IMAGE, timeout_seconds=45, max_output_bytes=65536, native_engine_reads=True)
        procedure = LocalProcedureBackend(self.root / name / 'procedure', resource_store=self.store)
        self.providers[name] = {'candidate': candidate, 'functions': functions, 'procedure': procedure}
        self.authorities[name] = {}
        for kind in ('candidate','functions'):
            self.authorities[name][kind] = DockerAuthority(self.providers[name][kind])
        write_json(self.root / 'native-authorities.json', {key:{kind:authority.expected for kind,authority in values.items()}
                    for key,values in self.authorities.items()})
        runtime = document('RuntimeSettings', {'backends': {'candidate': candidate.binding(self.store)},
                                              'participants': {'controller': {'candidate': 'candidate'}}})
        runner = InteractionEvaluationRunner(self.store, authored['evaluation'], runtime,
            state_dir=self.root / name / 'controller', candidate_backend=candidate, function_backend=functions,
            procedure_backend=procedure, initialization_schema=INITIAL_SCHEMA, run_id=name, shared_host=shared_host)
        self.runners[name] = runner
        return runner

    def step_until(self, runner, predicate):
        deadline, state = time.monotonic() + 1000, None
        while time.monotonic() < deadline:
            check_cancel(self.cancel_path)
            state = runner.step()
            check_cancel(self.cancel_path)
            value = predicate(state)
            if value is not None:
                return value
            if state['run']['sealed_at'] is not None:
                self.fail(f'{runner.run_id} sealed before the required fixture milestone; workspace={self.root}')
            time.sleep(.05)
        self.fail(f'{runner.run_id} did not finish: {state}; workspace={self.root}')

    @staticmethod
    def when_sealed(state):
        return state if state['run']['sealed_at'] is not None else None

    def assert_results(self, owner, peer, foreign):
        with database(self.store) as db:
            connections = {row['evaluation_run_id']: dict(row) for row in db.execute('''
                SELECT c.*, s.sender_id FROM evaluation_connections c
                JOIN evaluation_callback_stream_connections s USING (connection_id)''')}
            calls = [dict(row) for row in db.execute('SELECT * FROM evaluation_calls ORDER BY rowid')]
            messages = [{**dict(row), 'envelope': read_json(db, row['envelope_blob'])} for row in db.execute(
                'SELECT * FROM evaluation_program_messages ORDER BY actor_run_id,direction,sequence')]
            executions = [{**dict(row), 'evaluation_owner': _owner(db, json.loads(row['links_json']), row['cause_journal_id'], row['execution_id'])[1]}
                          for row in db.execute('SELECT * FROM evaluation_executions')]
            computations = {row['computation_id']: dict(row) for row in db.execute('SELECT * FROM evaluation_computations')}
            actors = {row['run_id']: dict(row) for row in db.execute('SELECT * FROM evaluation_actors')}
            adapters = [dict(row) for row in db.execute("SELECT * FROM evaluation_requests WHERE channel='adapter' AND method='submit_call'")]
            controls = [dict(row) for row in db.execute('SELECT * FROM evaluation_control_assignments')]
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evaluation_systems').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_measurements WHERE status<>'completed'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evaluation_candidate_runs WHERE closed_at IS NULL').fetchone()[0], 0)
        self.assertEqual(set(connections), {'owner', 'peer'})
        self.assertEqual(len({row['system_id'] for row in connections.values()}), 1)
        for field in ('connection_id', 'sender_id', 'environment_version'):
            self.assertEqual(len({row[field] for row in connections.values()}), 2)
        self.assertIsNone(connections['peer']['termination_confirmed_at'])
        self.assertLess(connections['peer']['disconnected_at'], connections['owner']['termination_confirmed_at'])
        measurements, score_evidence = {}, {}
        for name, state, ticks in [('owner', owner, [1, 2]), ('peer', peer, [3, 4])]:
            self.assertIsNotNone(state['run']['sealed_at'])
            self.assertEqual(state['blockers'], [])
            row, = state['report']['rows']
            self.assertEqual(row['status'], 'complete')
            score, = row['scores']
            self.assertEqual(score['status'], 'complete')
            self.assertEqual(score['value'], EXPECTED[name])
            identity, = score['measurement_ids']
            measurement = measurements[name] = read_measurement(self.store, identity)
            self.assertEqual(measurement['status'], 'completed')
            self.assertEqual(measurement['connection_id'], connections[name]['connection_id'])
            saved = read_score(self.store, score['score_id'])
            self.assertEqual(saved['result'], score)
            sample, = saved['input']['samples']
            history = sample['sources']['history']['value']
            self.assertEqual([record['system_time'] for record in history], ticks)
            self.assertEqual({record['sender_id'] for record in history}, {connections[name]['sender_id']})
            self.assertEqual([record['record_id'] for record in history], measurement['record_ids'])
            self.assertEqual(sample['context']['interval'], {'start': measurement['start'], 'end': measurement['end']})
            self.assertTrue(all(measurement['start']['position'] < item['position'] <= measurement['end']['position'] for item in history))
            score_evidence[name] = {'score': score, 'measurement': measurement, 'input': saved['input'],
                                    'computation': computations[saved['computation_id']]}
            with database(self.store) as db:
                db.execute('BEGIN')
                score_evidence[name]['boundary_evidence'] = verify_measurement_evidence(
                    db, measurement['measurement_id'], history, ticks=ticks)
        self.assertLessEqual(measurements['owner']['end']['position'], measurements['peer']['start']['position'])
        self.assertEqual(len(controls), 2)
        self.assertEqual({(row['revision'], row['active']) for row in controls}, {(2, 0)})
        self.assertEqual({row['measurement_id'] for row in controls}, {row['measurement_id'] for row in measurements.values()})

        inbound = [row for row in messages if row['direction'] == 'inbound']
        attacks = {row['envelope']['payload']['submission_id']: row for row in inbound
                   if row['envelope']['payload'].get('submission_id') in (ATTACK_HANDLE, ATTACK_MEASUREMENT)}
        self.assertEqual(set(attacks), {ATTACK_HANDLE, ATTACK_MEASUREMENT})
        self.assertEqual(len([row for row in inbound if row['envelope']['payload'].get('submission_id') in attacks]), 2)
        peer_actor = attacks[ATTACK_HANDLE]['actor_run_id']
        self.assertEqual(attacks[ATTACK_MEASUREMENT]['actor_run_id'], peer_actor)
        self.assertEqual(actors[peer_actor]['evaluation_run_id'], 'peer')
        handle_payload = attacks[ATTACK_HANDLE]['envelope']['payload']
        cross_payload = attacks[ATTACK_MEASUREMENT]['envelope']['payload']
        self.assertEqual((handle_payload['measurement_id'], handle_payload['reply_handle']),
                         (measurements['peer']['measurement_id'], foreign['reply_handle']))
        self.assertEqual(cross_payload['measurement_id'], foreign['measurement_id'])
        rejected, = [row for row in calls if row['submission_id'] == ATTACK_HANDLE]
        rejected_state = json.loads(rejected['state_json'])
        self.assertEqual(rejected_state['status'], 'rejected')
        self.assertEqual(rejected_state['error']['code'], 'forbidden')
        self.assertFalse(any(row['submission_id'] == ATTACK_MEASUREMENT for row in calls))
        errors = [row for row in messages if row['direction'] == 'outbound' and row['actor_run_id'] == peer_actor
                  and row['envelope']['payload'].get('related_message_id') == ATTACK_MEASUREMENT]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]['envelope']['payload'], {'type': 'interface_error',
                         'related_message_id': ATTACK_MEASUREMENT, 'code': 'forbidden'})
        feedback = [row for row in messages if row['direction'] == 'outbound' and row['actor_run_id'] == peer_actor
                    and row['envelope']['payload'].get('call_id') == rejected['call_id']
                    and row['envelope']['payload']['type'] == 'call_feedback']
        self.assertTrue(any(row['envelope']['payload']['status'] == 'rejected' for row in feedback))
        dispatched = {json.loads(row['progress_json'])['call_reconciliation']['call_id'] for row in adapters}
        self.assertEqual(len(adapters), 4)
        self.assertNotIn(rejected['call_id'], dispatched)
        self.assertEqual(len(calls), 5)
        for name, measurement in measurements.items():
            legal = [row for row in calls if row['measurement_id'] == measurement['measurement_id']
                     and row['submission_id'].startswith('legitimate-')]
            self.assertEqual([json.loads(row['state_json'])['result'] for row in legal], [1, 2])
            self.assertTrue(all(json.loads(row['state_json'])['status'] == 'succeeded' for row in legal))
        native = self.assert_native_executions(executions, messages, score_evidence)
        return {'connections': connections, 'scores': score_evidence, 'native_executions': native,
                'denials': {'reused_handle': {'inbound': attacks[ATTACK_HANDLE], 'call': rejected, 'feedback': feedback,
                                             'adapter_intent_absent': True},
                           'cross_measurement': {'inbound': attacks[ATTACK_MEASUREMENT], 'interface_errors': errors,
                                                 'call_absent': True, 'adapter_intent_absent': True}}}

    def assert_native_executions(self, executions, messages, scores):
        receipts, native_ids = [], set()
        backend_ids = [providers[kind].backend_id for providers in self.providers.values() for kind in ('candidate', 'functions')]
        self.assertEqual(len(set(backend_ids)), 4)
        for name, providers in self.providers.items():
            for kind in ('candidate', 'functions'):
                backend = providers[kind]
                original = [row for row in executions if row['backend_id'] == backend.backend_id]
                self.assertTrue(original)
                if kind == 'candidate':
                    self.assertEqual(len(original), 1)
                with backend.journal.database() as db:
                    jobs = {row[0] for row in db.execute('SELECT submission FROM jobs')}
                self.assertEqual(jobs, {row['submission_id'] for row in original})
                for row in original:
                    self.assertEqual(row['evaluation_owner'], name)
                    identity = row['backend_execution_id']
                    self.assertRegex(identity, r'^[0-9a-f]{64}$')
                    self.assertNotIn(identity, native_ids)
                    native_ids.add(identity)
                    job = backend.journal.read(row['submission_id'])
                    self.assertEqual(job['container_id'], identity)
                    state = json.loads(row['state_json'])
                    self.assertEqual(state['status'], 'succeeded', state)
                    self.assertFalse(state['uncertainty'])
                    if kind == 'candidate':
                        actor_id, = [link['id'] for link in json.loads(row['links_json']) if link['kind'] == 'program_run']
                        actor_messages = [entry for entry in messages if entry['actor_run_id'] == actor_id]
                        with backend.channel.database() as db:
                            provider_messages = {(entry['direction'], entry['message_id']): json.loads(bytes(entry['frame']))
                                                 for entry in db.execute('SELECT * FROM messages WHERE submission=?', (row['submission_id'],))}
                        for message in actor_messages:
                            self.assertEqual(provider_messages[(message['direction'], message['message_id'])], message['envelope'])
                    receipts.append({'evaluation': name, 'kind': kind, 'execution': row,
                                     'lifecycle_transport':'engine_http' if kind == 'functions' else 'docker_cli',
                                     'native_engine_reads':backend.config['native_engine_reads']})
            score_computation = scores[name]['computation']
            self.assertIsNotNone(score_computation['finished_at'])
            self.assertIsNone(score_computation['error_json'])
            attempt, = json.loads(score_computation['attempts_json'])
            execution, = [row for row in executions if row['execution_id'] == attempt]
            self.assertEqual(execution['backend_id'], providers['functions'].backend_id)
        return receipts

    def assert_lifecycles(self, receipts):
        """Bind each execution to its provider, physical exit and exact removal."""
        containers = self.cleanup_receipt['containers']
        self.assertEqual(len(containers), len(receipts))
        with read_database(self.store) as db:
            for item in receipts:
                name, kind, row = item['evaluation'], item['kind'], item['execution']
                backend = self.providers[name][kind]
                submission = row['submission_id']
                cleanup = one([entry for entry in containers if entry['backend_id'] == backend.backend_id
                               and entry['submission_id'] == submission and entry['kind'] == kind],
                              'Original cleanup receipt is missing or ambiguous')
                execution = _read_execution(db, row['execution_id'])
                execution['evaluation_owner'] = _owner(db, execution['links'], execution['cause_journal_id'],
                                                        execution['execution_id'])[1]
                provider, job, evidence, _ = provider_snapshot(backend, submission)
                item['lifecycle'] = verify_shared_lifecycle(kind=kind, owner=name, execution=execution,
                    provider=provider, job=job, evidence=evidence, cleanup=cleanup,
                    authority=self.authorities[name][kind].expected)
                item['provider_receipts'] = [entry for entry in evidence if entry['kind'] in (
                    'create_intent', 'create_receipt', 'create_reconciled', 'start_receipt',
                    'guardian_result', 'guardian_observation')]

    def cleanup_native(self, *, require_success):
        self.cleanup_attempts += 1
        receipt = self.cleanup_receipt
        previously_removed = {item['container_id']:deepcopy(item) for item in receipt['containers'] if item.get('confirmed_absent')}
        receipt.update(confirmed=False, errors=[], containers=[], procedures=[], inventories=[])
        attempt_path = self.root / f'native-cleanup-attempt-{self.cleanup_attempts}.json'

        def save():
            write_json(attempt_path, receipt)
            write_json(self.root / 'native-cleanup.json', receipt)

        # Stop only the original Procedures first. Unconfirmed Procedure exit
        # prevents removal while a trusted local process could still submit work.
        for name, providers in self.providers.items():
            procedure = providers['procedure']
            try:
                with procedure.store.database() as db:
                    rows = [dict(row) for row in db.execute('SELECT submission,native_id FROM runs')]
                for row in rows:
                    state = procedure.inspect(row['submission'], row['native_id'])
                    if state['status'] not in TERMINAL and not require_success:
                        cancellation = procedure.cancel(row['native_id'])
                        receipt['procedures'].append({'evaluation':name,'submission_id':row['submission'],
                                                      'cancel_receipt':cancellation})
                        save()
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        state = procedure.inspect(row['submission'], row['native_id'])
                        if state['status'] in TERMINAL and not state['uncertainty'] and not state['native']['broker_alive']:
                            break
                        time.sleep(.05)
                    receipt['procedures'].append({'evaluation': name, 'submission_id': row['submission'], 'state': state})
                    self.assertIn(state['status'], {'succeeded'} if require_success else TERMINAL)
                    self.assertFalse(state['uncertainty'])
                    self.assertFalse(state['native']['broker_alive'])
            except BaseException as error:
                receipt['errors'].append(f'{name}/procedure: {type(error).__name__}: {error}')
            save()
        if receipt['errors']:
            self.fail('Procedure cleanup is unconfirmed; containers retained: ' + str(receipt['errors']))

        # Cancellation uses the same Core lifecycle as a terminal Procedure.
        # Pump both original runners so Candidate cancellation/result evidence,
        # outstanding computations and shared connection closure are recorded.
        pending = dict(reversed(list(self.runners.items())))
        deadline = time.monotonic() + 180
        receipt['core_settlement'] = {}
        while pending and time.monotonic() < deadline:
            for name, runner in list(pending.items()):
                try:
                    state = runner.step()
                    receipt['core_settlement'][name] = {'sealed_at':state['run']['sealed_at'],'blockers':state['blockers']}
                    if state['run']['sealed_at'] is not None:
                        del pending[name]
                except BaseException as error:
                    receipt['errors'].append(f'{name}/settle: {type(error).__name__}: {error}')
                    del pending[name]
            save()
            if pending:
                time.sleep(.05)
        if pending:
            receipt['errors'].append('Core settlement deadline exceeded: '+', '.join(pending))
        if receipt['errors']:
            save()
            self.fail('Original Core settlement unconfirmed; containers retained: '+str(receipt['errors']))

        final_scopes = []
        for name, providers in self.providers.items():
            for kind in ('candidate', 'functions'):
                backend = providers[kind]
                authority = self.authorities.get(name, {}).get(kind)
                with backend.journal.database() as db:
                    submissions = [row[0] for row in db.execute('SELECT submission FROM jobs')]
                identities = []
                for submission in submissions:
                    item = {'evaluation': name, 'kind': kind, 'backend_id': backend.backend_id, 'submission_id': submission}
                    receipt['containers'].append(item)
                    try:
                        self.assertIsNotNone(authority, 'Original provider authority was not pinned; retain native evidence')
                        def core_state():
                            with database(self.store) as db:
                                rows = list(db.execute('SELECT state_json FROM evaluation_executions WHERE backend_id=? AND submission_id=?',
                                                       (backend.backend_id,submission)))
                            self.assertEqual(len(rows),1)
                            return json.loads(rows[0]['state_json'])
                        prior = next((value for value in previously_removed.values()
                                      if value['backend_id'] == backend.backend_id and value['submission_id'] == submission),None)
                        clean_submission(backend,kind,submission,authority,item,save,core_state,
                                         require_success=require_success,prior=prior)
                        identities.append(item['container_id'])
                    except BaseException as error:
                        item['error'] = f'{type(error).__name__}: {error}'
                        receipt['errors'].append(f'{name}/{kind}/{submission}: {item["error"]}')
                    save()
                try:
                    self.assertIsNotNone(authority, 'Original authority unavailable for final inventory')
                    self.assertEqual(len(identities),len(submissions), 'Not every original submission has an absence receipt')
                    with backend.journal.database() as db:
                        self.assertEqual({row[0] for row in db.execute('SELECT submission FROM jobs')},set(submissions),
                                         'Provider admitted another submission during cleanup')
                    marker = ('optpilot.candidate=' if kind == 'candidate' else 'optpilot.backend=')+backend.backend_id
                    receipt['inventories'].append({'evaluation':name,'kind':kind,
                                                  **verify_final_inventory(authority,identities,marker)})
                    final_scopes.append((name,kind,backend,authority,identities,marker,set(submissions)))
                except BaseException as error:
                    receipt['errors'].append(f'{name}/{kind}/inventory: {type(error).__name__}: {error}')
                save()
        # Repeat every original provider's scope after the last removal, rather
        # than treating each provider's earlier local check as the global end.
        for name,kind,backend,authority,identities,marker,submissions in final_scopes:
            try:
                with backend.journal.database() as db:
                    self.assertEqual({row[0] for row in db.execute('SELECT submission FROM jobs')},submissions)
                receipt['inventories'].append({'evaluation':name,'kind':kind,'final_pass':True,
                                              **verify_final_inventory(authority,identities,marker)})
            except BaseException as error:
                receipt['errors'].append(f'{name}/{kind}/final-inventory: {type(error).__name__}: {error}')
            save()
        receipt['confirmed'] = not receipt['errors']
        save()
        self.assertTrue(receipt['confirmed'], receipt['errors'])

    def stop_factory(self):
        process = self.factory
        process.terminate()
        code = process.wait(timeout=15)
        process.stdout.close()
        self.factory = None
        self.assertEqual(code, 0)
        return code

    def cleanup(self):
        errors = []
        if not self.native_cleanup_complete:
            try:
                self.cleanup_native(require_success=False)
            except BaseException as error:
                errors.append(error)
        for runner in reversed(list(self.runners.values())):
            try:
                runner.close()
            except BaseException as error:
                errors.append(error)
        for providers in self.providers.values():
            for kind in ('candidate','functions'):
                reader = providers[kind]._engine_reader
                if reader is not None:
                    reader.close()
        if self.factory is not None:
            self.stop_factory()
        if may_remove_workspace(self.native_cleanup_complete,self.qualification_passed,errors,
                                os.environ.get('OPTPILOT_KEEP_INTERACTION_TESTS') == '1',self.cancel_path):
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)
        else:
            print('Retained native shared evidence: ' + str(self.root), flush=True)
        if errors:
            raise errors[0]


if __name__ == '__main__':
    if sys.argv[1:] == ['_qualify']:
        result = unittest.TextTestRunner(verbosity=2).run(_NativeSharedQualification('qualify'))
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()
