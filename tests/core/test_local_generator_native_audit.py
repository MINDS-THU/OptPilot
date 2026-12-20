"""Offline lifecycle counterexamples: no native providers or authored processes."""
from contextlib import contextmanager
from copy import deepcopy
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import _local_generator_native_audit as audit
import _local_generator_native_qualification as qualification
from test_native_lifecycle_audit import function_evidence
from optpilot._content_identity import request_digest
from optpilot._experiment_store import read_database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_store import read_definition
from optpilot.definition_resources import freeze_directory


def failed_function(*, recovered=False):
    inputs = function_evidence(recovered=recovered)
    inputs.pop('kind')
    inputs['provider']['config']['config']['max_output_bytes'] = 65536
    value = {'exit_code': 1, 'stdout': '', 'stdout_bytes': 0, 'stdout_truncated': False,
             'stderr': 'Traceback (most recent call last):\n  File "functions.py", line 1, in feedback\nValueError: private feedback failure\n',
             'stderr_truncated': False, 'cancelled': False, 'timed_out': False, 'launch_error': None}
    value['stderr_bytes'] = len(value['stderr'].encode())
    data = inputs['job']['data']
    data['result']['value'] = value
    data['status']['status'] = 'failed'
    data['native']['State']['ExitCode'] = 1
    data['status']['native']['state'] = deepcopy(data['native']['State'])
    inputs['execution'].update(request=deepcopy(inputs['job']['request']), result=deepcopy(data['result']), state=deepcopy(data['status']), execution_id='execution-original')
    inputs['cleanup'].update(terminal_execution_proof=deepcopy(data['status']), native_before=deepcopy(data['native']), native_terminal=deepcopy(data['native']))
    for row in inputs['evidence']:
        if row['kind'] == 'inspection' and row['value']['State']['Status'] == 'exited':
            row['value'] = deepcopy(data['native'])
        if row['kind'] == 'guardian_result':
            row['value'] = {'value': deepcopy(value), 'raw_stdout_base64': '', 'raw_stderr_base64': base64.b64encode(value['stderr'].encode()).decode()}
    if not recovered:
        inputs['evidence'].insert(0, {'submission': inputs['job']['submission'], 'sequence': 0, 'observed_at': 0.,
                                     'kind': 'create_intent', 'value': audit.expected_intent(inputs['provider'], inputs['job'])})
    return inputs


def generator_evidence(*, cancelled=False):
    inputs = function_evidence()
    inputs.pop('kind')
    provider = inputs['provider']
    submission = 'generator-program:generator:original'
    identity = 'a' * 64
    name = 'optpilot-candidate-' + hashlib.sha256((provider['identity'] + '\0' + submission).encode()).hexdigest()
    request = {'backend_id': provider['identity'], 'implementation': provider['config']['implementation'],
               'image_id': provider['config']['config']['image_id'],
               'input': {'start': {'message_id': 'program-started:generator:original', 'sequence': 1,
                                  'payload': {'type': 'program_started', 'role': 'generator', 'program_run_id': 'generator:original',
                                              'options': {}, 'instances': []}}}}
    value = {'exit_code': -9 if cancelled else 0, 'stderr': '', 'stderr_bytes': 0, 'stderr_truncated': False,
             'protocol_error': None, 'cancelled': cancelled}
    outcome = 'cancelled' if cancelled else 'succeeded'
    guardian = {'status': outcome, 'uncertainty': False, 'result': value, 'sandbox_empty': True,
                'cancel_requested': cancelled, 'started_at': 10., 'ended_at': 11., 'child_pid': 50}
    state = {'backend_execution_id': identity, 'status': outcome, 'uncertainty': False, 'native': {'guardian': guardian, 'image_id': request['image_id']}}
    data = {'name': name, 'container_id': identity, 'status': state, 'result': {'status': 'available', 'value': value},
            'cancel_requested': cancelled}
    job = {'submission': submission, 'request': request, 'data': data}
    mounts = [{'Type': 'bind', 'Source': '/original/provider/jobs/' + name + '/' + leaf, 'Target': '/optpilot/' + leaf,
               'ReadOnly': True, 'BindOptions': {'NonRecursive': True}} for leaf in ('source', 'sdk', 'runtime', 'resources')]
    native = {'Id': identity, 'Name': '/' + name, 'Image': request['image_id'], 'RestartCount': 0,
              'Config': {'Image': request['image_id'], 'Labels': {'optpilot.candidate': provider['identity'], 'optpilot.request': request_digest(request)},
                         'User': '0:0', 'Entrypoint': ['/usr/local/bin/python3'], 'Cmd': ['-I', '-B', '/optpilot/runtime/guardian.py'],
                         'WorkingDir': '/optpilot/runtime', 'Healthcheck': {'Test': ['NONE']}},
              'HostConfig': {'ReadonlyRootfs': True, 'NetworkMode': 'none', 'CapDrop': ['ALL'], 'CapAdd': ['SETUID', 'SETGID', 'KILL'],
                             'SecurityOpt': ['no-new-privileges'], 'Memory': 268435456, 'NanoCpus': 1000000000, 'PidsLimit': 64,
                             'IpcMode': 'private', 'Tmpfs': CandidateDockerBackend._tmpfs({'request': request}),
                             'RestartPolicy': {'Name': 'no'}, 'LogConfig': {'Type': 'none'}, 'Mounts': mounts},
              'Mounts': [{'Type': 'bind', 'Source': mount['Source'], 'Destination': mount['Target'], 'RW': False} for mount in mounts],
              'State': {'Status': 'running', 'Running': True, 'ExitCode': 0}}
    execution = {**inputs['execution'], 'execution_id': 'execution-original', 'submission_id': submission,
                 'request': deepcopy(request), 'state': deepcopy(state), 'result': deepcopy(data['result'])}
    cleanup = {**inputs['cleanup'], 'submission_id': submission, 'native_before': deepcopy(native),
               'native_terminal': {**deepcopy(native), 'State': {'Status': 'exited', 'Running': False, 'ExitCode': 137}},
               'terminal_execution_proof': deepcopy(state), 'guardian_terminal_proof': {
                   'core_state': deepcopy(state), 'job_status': deepcopy(state), 'job_result': deepcopy(data['result']),
                   'live_rpc': deepcopy(guardian), 'submission_lock_held': True},
               'guardian_stop': {'args': ['container', 'stop', '--timeout', '2', identity], 'returncode': 0,
                                 'stdout': identity + '\n', 'stderr': ''}}
    def row(sequence, kind, value):
        return {'submission': submission, 'sequence': sequence, 'observed_at': float(sequence), 'kind': kind, 'value': deepcopy(value)}
    evidence = [row(1, 'create_receipt', {'returncode': 0}), row(2, 'start_receipt', {'returncode': 0})]
    if cancelled:
        evidence.extend([row(3, 'cancel_intent', {'requested': True}), row(4, 'cancel_receipt', {'accepted': True})])
    evidence.append(row(5, 'guardian_observation', guardian))
    inputs.update(job=job, execution=execution, cleanup=cleanup, evidence=evidence)
    return inputs


class GeneratorNativeAuditTests(unittest.TestCase):
    def test_generator_success_and_cancel_keep_original_wire_and_distinct_container_exit(self):
        for cancelled in (False, True):
            inputs = generator_evidence(cancelled=cancelled)
            original = deepcopy(inputs)
            with (patch.object(CandidateDockerBackend, '__init__', side_effect=AssertionError('provider constructed')),
                  patch('subprocess.Popen', side_effect=AssertionError('process started')),
                  patch('socket.create_connection', side_effect=AssertionError('socket opened'))):
                result = audit.audit_generator(outcome='cancelled' if cancelled else 'succeeded', **inputs)
            self.assertEqual(result['kind'], 'generator')
            self.assertEqual(result['child_exit_code'], -9 if cancelled else 0)
            self.assertEqual(result['guardian_container_exit_code'], 137)
            self.assertEqual(inputs, original)

    def test_generator_cannot_be_relabelled_as_candidate(self):
        inputs = generator_evidence()
        inputs['job']['request']['input']['start']['payload']['role'] = 'candidate'
        inputs['execution']['request'] = deepcopy(inputs['job']['request'])
        with self.assertRaisesRegex(ValueError, 'wire is not Generator'):
            audit.audit_generator(outcome='succeeded', **inputs)

    def test_generator_state_result_owner_and_scope_counterexamples(self):
        changes = [lambda i: i['execution'].update(evaluation_owner='foreign'),
                   lambda i: i['execution']['result']['value'].update(exit_code=1),
                   lambda i: i['cleanup']['terminal_execution_proof'].update(status='cancelled'),
                   lambda i: i['cleanup']['removal']['args'].__setitem__(-1, 'b' * 64),
                   lambda i: i['cleanup']['native_before']['HostConfig']['Tmpfs'].pop('/artifacts'),
                   lambda i: i['cleanup']['guardian_terminal_proof']['live_rpc'].update(sandbox_empty=False)]
        for change in changes:
            inputs = generator_evidence()
            change(inputs)
            with self.assertRaises(ValueError):
                audit.audit_generator(outcome='succeeded', **inputs)

    def test_generator_saved_image_cannot_drift_even_when_all_states_agree(self):
        inputs = generator_evidence()
        for state in (inputs['job']['data']['status'], inputs['execution']['state'], inputs['cleanup']['terminal_execution_proof'],
                      inputs['cleanup']['guardian_terminal_proof']['core_state'], inputs['cleanup']['guardian_terminal_proof']['job_status']):
            state['native']['image_id'] = 'sha256:' + '0' * 64
        with self.assertRaisesRegex(ValueError, 'saved image identity'):
            audit.audit_generator(outcome='succeeded', **inputs)

    def test_cancel_requires_original_accepted_receipt_before_terminal_observation(self):
        for kind in ('cancel_intent', 'cancel_receipt', 'start_receipt', 'guardian_observation'):
            inputs = generator_evidence(cancelled=True)
            inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] != kind]
            with self.assertRaises(ValueError):
                audit.audit_generator(outcome='cancelled', **inputs)
        inputs = generator_evidence(cancelled=True)
        inputs['evidence'][3]['value']['accepted'] = False
        with self.assertRaises(ValueError):
            audit.audit_generator(outcome='cancelled', **inputs)

    def test_failed_feedback_direct_and_recovered_preserve_nonzero_original(self):
        for recovered in (False, True):
            inputs = failed_function(recovered=recovered)
            original = deepcopy(inputs)
            result = audit.audit_failed_feedback(**inputs)
            self.assertEqual(result['outcome'], 'failed')
            self.assertEqual(result['http_create_status'], None if recovered else 201)
            self.assertEqual(inputs, original)

    def test_other_function_failure_cannot_be_accepted_as_expected_feedback(self):
        for key, value in [('exit_code', 2), ('timed_out', True), ('cancelled', True), ('stderr_truncated', True),
                           ('stderr', 'ValueError: a different error\n')]:
            inputs = failed_function()
            inputs['job']['data']['result']['value'][key] = value
            inputs['execution']['result'] = deepcopy(inputs['job']['data']['result'])
            with self.assertRaises(ValueError):
                audit.audit_failed_feedback(**inputs)

    def test_failed_feedback_raw_bytes_intent_and_native_exit_are_required(self):
        inputs = failed_function()
        inputs['evidence'][-1]['value']['raw_stderr_base64'] = base64.b64encode(b'foreign').decode()
        with self.assertRaises(ValueError):
            audit.audit_failed_feedback(**inputs)
        inputs = failed_function()
        inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] != 'create_intent']
        with self.assertRaises(ValueError):
            audit.audit_failed_feedback(**inputs)
        for where in ('native_before', 'native_terminal'):
            inputs = failed_function()
            inputs['cleanup'][where]['State']['ExitCode'] = 0
            with self.assertRaises(ValueError):
                audit.audit_failed_feedback(**inputs)

    def test_source_proof_reads_actual_frozen_fixture_and_rejects_other_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (patch('subprocess.Popen', side_effect=AssertionError('process')),
                  patch('socket.create_connection', side_effect=AssertionError('socket'))):
                case = qualification.author(root / 'case', 'success', 'sha256:' + '1' * 64, sys.executable)
            evaluation = read_definition(case['store'], case['evaluation_ref'])['document']['spec']
            generator = read_definition(case['store'], evaluation['participants']['search'])['document']['spec']
            with read_database(case['store']) as db:
                result = audit.source_proof(db, generator['program']['source'], audit.FIXTURE / 'generator-evaluation/generator')
            self.assertEqual(set(result), {'generator.py'})
            source = root / 'foreign'
            source.mkdir()
            (source / 'generator.py').write_text('print("foreign")\n')
            foreign = freeze_directory(case['store'], source)
            with read_database(case['store']) as db:
                with self.assertRaisesRegex(ValueError, 'fixed qualification fixture'):
                    audit.source_proof(db, foreign, audit.FIXTURE / 'generator-evaluation/generator')

    def test_prior_removal_requires_complete_original_receipt_not_synthesized_fields(self):
        original = {'kind': 'generator', 'backend_id': 'b', 'submission_id': 's', 'container_id': 'a' * 64,
                    'evaluation': 'e', 'terminal_execution_proof': {'status': 'cancelled'}, 'removal': {'original': True}}
        current = {key: value for key, value in original.items() if key != 'removal'}
        current.update(prior_exact_removal_confirmed=True, confirmed_absent=True)
        receipt = {'containers': [current], 'previous_removals': [original]}
        self.assertIs(audit.cleanup_proof(receipt, 'generator', 'b', 's'), original)
        receipt['previous_removals'] = [current]
        with self.assertRaises(ValueError):
            audit.cleanup_proof(receipt, 'generator', 'b', 's')

    def test_audit_failure_is_reported_after_cleanup_and_immutable_attempts_remain(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = {'root': Path(tmp), 'state': Path(tmp), 'run_id': 'original'}
            @contextmanager
            def lock(path):
                yield
            with (patch.object(qualification, '_controller_lock', lock),
                  patch.object(audit, 'audit_case', return_value={'status': 'failed', 'errors': ['original mismatch']})):
                with self.assertRaisesRegex(ValueError, 'lifecycle audit failed'):
                    qualification.audit_lifecycle(case, {'confirmed': True})
                first = {p: p.read_bytes() for p in Path(tmp).rglob('*.json')}
                with self.assertRaises(ValueError):
                    qualification.audit_lifecycle(case, {'confirmed': True})
            self.assertEqual({p: p.read_bytes() for p in first}, first)
            self.assertEqual(len(list(Path(tmp).glob('attempts/lifecycle-audit-*/report.json'))), 2)


    def test_collector_routes_actual_outcomes_and_detects_extra_provider_submission(self):
        generator = generator_evidence()
        failure = failed_function()
        successful = failed_function()
        successful['execution']['execution_id'] = 'execution-success'
        successful['execution']['state']['status'] = 'succeeded'
        jobs = {'search': generator, 'control': deepcopy(generator), 'slow': failure, 'permission': successful}
        for submission, inputs in jobs.items():
            inputs['execution']['execution_id'] = submission
            inputs['execution']['submission_id'] = submission
            inputs['execution']['backend_id'] = 'g' if submission in ('search', 'control') else 'f'
            inputs['execution'].update(links=[], cause_journal_id=None)
        rows = [{'execution_id': key, 'submission_id': key, 'backend_id': item['execution']['backend_id']} for key, item in jobs.items()]
        class DB:
            def execute(self, sql, args=()):
                if 'evaluation_runs' in sql:
                    return SimpleNamespace(fetchone=lambda: {'sealed_at': 1, 'evaluation_version': 'v-original'})
                if 'evaluation_executions' in sql:
                    return iter(rows)
                raise AssertionError(sql)
        @contextmanager
        def reader(_):
            yield DB()
        @contextmanager
        def lock(_):
            yield
        case = {'store': 'unused', 'run_id': 'owner', 'evaluation_ref': 'v-original', 'mode': 'success',
                'providers': {kind: SimpleNamespace(backend_id=identity, journal=SimpleNamespace(lock=lock))
                              for kind, identity in [('generator', 'g'), ('functions', 'f'), ('procedure', 'p')]},
                'authorities': {kind: SimpleNamespace(expected={}) for kind in ('generator', 'functions')}}
        cleanup = {'confirmed': True, 'containers': [dict(kind='generator' if row['backend_id'] == 'g' else 'functions',
                    backend_id=row['backend_id'], submission_id=row['submission_id']) for row in rows]}
        extra = False
        def snapshot(backend, submission):
            ids = {row['submission_id'] for row in rows if row['backend_id'] == backend.backend_id}
            if extra:
                ids.add('untracked')
            if submission is None:
                return {}, None, [], ids
            item = jobs[submission]
            return item['provider'], item['job'], item['evidence'], ids
        captured, evidence = [], {}
        def generator_audit(*, outcome, **inputs):
            captured.append(('generator', outcome, inputs['execution']['state']['status']))
            return {'status': 'passed'}
        def function_audit(**inputs):
            captured.append(('functions', 'failed', inputs['execution']['state']['status']))
            return {'status': 'passed'}
        with (patch.object(audit, 'read_database', reader), patch.object(audit, 'fixed_definition'),
              patch.object(audit, 'provider_snapshot', snapshot),
              patch.object(audit, 'procedure_provenance', return_value={'status': 'passed'}),
              patch.object(audit, '_read_execution', side_effect=lambda db, key: deepcopy(jobs[key]['execution'])),
              patch.object(audit, '_owner', return_value=([], 'owner')),
              patch.object(audit, 'cleanup_proof', return_value={}),
              patch.object(audit, 'generator_provenance', side_effect=lambda db, case, execution: {
                  'actor': {'participant': execution['execution_id']}, 'outcome': 'succeeded'}),
              patch.object(audit, 'feedback_provenance', return_value={'actual': 'slow feedback'}),
              patch.object(audit, 'audit_generator', generator_audit),
              patch.object(audit, 'audit_failed_feedback', function_audit),
              patch.object(audit, 'common', return_value=lambda kind: []),
              patch.object(audit, 'function_creation'),
              patch.object(audit, 'audit_execution', return_value={'status': 'passed'})):
            result = audit.audit_case(case, cleanup, lambda name, value: evidence.update({name: deepcopy(value)}))
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(captured, [('generator', 'succeeded', 'succeeded'), ('generator', 'succeeded', 'succeeded'),
                                        ('functions', 'failed', 'failed')])
            self.assertEqual(len(evidence), 9)
            with patch.object(audit, 'audit_failed_feedback', side_effect=ValueError('terminal mismatch')):
                result = audit.audit_case(case, cleanup, lambda *args: None)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(len(result['executions']), 4)
            self.assertIn('terminal mismatch', result['errors'][0])
            rows.append({'execution_id': 'foreign', 'submission_id': 'foreign', 'backend_id': 'foreign'})
            with self.assertRaisesRegex(ValueError, 'Unexpected Core provider'):
                audit.audit_case(case, cleanup, lambda *args: None)
            rows.pop()
            extra = True
            with self.assertRaisesRegex(ValueError, 'coverage differs'):
                audit.audit_case(case, cleanup, lambda *args: None)

    def test_provider_snapshot_keeps_compressed_original_evidence_and_is_read_only(self):
        import sqlite3
        import zlib
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'execution.sqlite3'
            inputs = failed_function()
            provider = inputs['provider']
            raw = b'Z' + zlib.compress(json.dumps(inputs['cleanup']['native_before']).encode())
            config = json.dumps(provider['config'])
            with sqlite3.connect(path) as db:
                db.executescript('CREATE TABLE provider(identity,config,endpoint); CREATE TABLE jobs(submission,request,data); '
                                 'CREATE TABLE evidence(sequence,submission,kind,value,observed_at);')
                db.execute('INSERT INTO provider VALUES (?,?,?)', (provider['identity'], config, json.dumps(provider['endpoint'])))
                db.execute('INSERT INTO jobs VALUES (?,?,?)', (inputs['job']['submission'], json.dumps(inputs['job']['request']), json.dumps(inputs['job']['data'])))
                db.execute('INSERT INTO evidence VALUES (1,?,?,?,1)', (inputs['job']['submission'], 'inspection', raw))
            original = path.read_bytes()
            backend = SimpleNamespace(backend_id=provider['identity'], journal=SimpleNamespace(path=path, config=config))
            returned, job, evidence, ids = audit.provider_snapshot(backend, inputs['job']['submission'])
            self.assertEqual(returned, provider)
            self.assertEqual(job, inputs['job'])
            self.assertEqual(ids, {inputs['job']['submission']})
            self.assertEqual(evidence[0]['original_sha256'], hashlib.sha256(raw).hexdigest())
            self.assertEqual(evidence[0]['value'], inputs['cleanup']['native_before'])
            self.assertEqual(original, path.read_bytes())

    def test_procedure_terminal_proof_preserves_earlier_broker_observation(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'procedure.sqlite3'
            state = {'status': 'succeeded', 'uncertainty': False, 'backend_execution_id': 'native-p', 'native': {
                'host': 'trusted_local_developer', 'phase': 'terminal', 'broker_alive': True, 'broker_pid': 10,
                'child_pid': 11, 'accepted_at': 1., 'started_at': 2., 'ended_at': 3., 'exit_code': 0, 'protocol_error': None}}
            later = deepcopy(state)
            later['native']['broker_alive'] = False
            spec = {'procedure': {'source': 'fixed'}, 'procedure_options': {}}
            execution = {'execution_id': 'execution-p', 'backend_id': 'p', 'submission_id': 'procedure:actor-p',
                'backend_execution_id': 'native-p', 'state': state, 'links': [{'kind': 'evaluation_run', 'id': 'owner'},
                {'kind': 'program_run', 'id': 'actor-p'}], 'cause_journal_id': None, 'request': {'original': True},
                'backend_binding': {'original': 'binding'}, 'backend_description': {'original': 'description'},
                'input': {'program': spec['procedure'], 'start': {'type': 'program_started', 'program_run_id': 'actor-p',
                    'role': 'procedure', 'options': {}, 'evaluation': spec}},
                'result': {'status': 'available', 'value': {'exit_code': 0, 'protocol_error': None, 'cancelled': False}}}
            data = {'status': 'succeeded', 'broker_pid': 10, 'child_pid': 11, 'exit_code': 0,
                    'protocol_error': None, 'cancelled': False}
            with sqlite3.connect(path) as db:
                db.executescript('CREATE TABLE provider(identity,binding); '
                    'CREATE TABLE runs(submission,program_run_id,native_id,request,phase,data,accepted_at,started_at,ended_at);')
                db.execute('INSERT INTO provider VALUES (?,?)', ('p', 'original-binding'))
                db.execute('INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)', ('procedure:actor-p', 'actor-p', 'native-p',
                    json.dumps(execution['request']), 'terminal', json.dumps(data), 1., 2., 3.))
            case = {'run_id': 'owner', 'mode': 'success', 'providers': {'procedure': SimpleNamespace(backend_id='p',
                    store=SimpleNamespace(path=path, binding='original-binding'))}}
            run = {'procedure_run_id': 'actor-p', 'evaluation_version': 'fixed', 'resolution_json': json.dumps({'interaction': {
                'procedure_backend': execution['backend_binding'], 'procedure_description': execution['backend_description']}})}
            cleanup = {'procedures': [{'submission': 'procedure:actor-p', 'native_id': 'native-p', 'state': later}]}
            rows = [{'backend_id': 'p', 'execution_id': 'execution-p'}]
            original = deepcopy(execution)
            with (patch.object(audit, '_read_execution', return_value=execution),
                  patch.object(audit, '_owner', return_value=([], 'owner')),
                  patch.object(audit, 'fixed_definition', return_value={'spec': spec})):
                result = audit.procedure_provenance(None, case, run, rows, cleanup)
                self.assertEqual(result['status'], 'passed')
                self.assertEqual(execution, original)
                self.assertTrue(result['execution']['state']['native']['broker_alive'])
                self.assertFalse(result['cleanup']['state']['native']['broker_alive'])
                with self.assertRaisesRegex(ValueError, 'coverage differs'):
                    audit.procedure_provenance(None, case, run, rows + rows, cleanup)
                later['native']['exit_code'] = 1
                with self.assertRaisesRegex(ValueError, 'changed beyond'):
                    audit.procedure_provenance(None, case, run, rows, cleanup)

    def test_repeated_cleanup_keeps_first_complete_removal(self):
        complete = {'backend_id': 'b', 'submission_id': 's', 'confirmed_absent': True, 'removal': {'original': True}}
        retry = {key: value for key, value in complete.items() if key != 'removal'}
        retry['prior_exact_removal_confirmed'] = True
        previous = {'previous_removals': [complete], 'containers': [retry]}
        for _ in range(3):
            kept = qualification.retained_removals(previous)
            self.assertIs(kept['b', 's'], complete)
            previous = {'previous_removals': list(kept.values()), 'containers': [retry]}


class OriginalLedgerProvenanceTests(unittest.TestCase):
    """Exercise actual Core admission/permissions with explicit provider doubles."""
    def setUp(self):
        from test_generator_execution import GeneratorProviderDouble
        from test_function_runtime import BackendDouble, raw_output
        from test_interaction_generator_docker import build_generator_evaluation
        from optpilot._evaluation_trial_completion import TrialProcedureServices
        from optpilot._evaluation_trials import trial_service_resolution
        from optpilot._generator_execution import GeneratorExecutionManager
        from optpilot._generator_services import GeneratorTrialGateway
        from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation
        from optpilot.procedure_services import ProcedureService, ProcedureServiceGateway, procedure_service_resolution
        temporary = tempfile.TemporaryDirectory(prefix='local-generator-audit-ledger-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = root / 'store'
        self.generator = GeneratorProviderDouble(root / 'generator', resource_store=self.store, image_id='sha256:' + '1' * 64)
        ref, runtime, training, final = build_generator_evaluation(self.store, self.generator.binding)
        spec = read_definition(self.store, ref)['document']['spec']
        self.case = {'run_id': 'original', 'mode': 'success', 'training': training, 'evaluation_ref': ref, 'store': self.store}
        class Functions(BackendDouble):
            def submit(provider, submission, request):
                result = super().submit(submission, request)
                if request['input']['command'][-1] == 'feedback':
                    result['status'] = 'failed'
                return result
            def results(provider, identity):
                result = super().results(identity)
                if provider.requests[identity.removeprefix('native:')]['input']['command'][-1] == 'feedback':
                    result['value'] = deepcopy(failed_function()['job']['data']['result']['value'])
                return result
        self.functions = Functions(SimpleNamespace(store=self.store, function=spec['permissions']))
        self.functions.output = raw_output('true')
        def start(store, journal_id, params):
            return {'outcome': 'ok', 'value': self.manager.start_generator(journal_id, params)}
        services = {**TrialProcedureServices(self.functions).definitions(),
                    'start_generator': ProcedureService({'type': 'object'}, {'type': 'string'}, start)}
        resolution = procedure_service_resolution(self.store, services, evaluation_version=ref, permission_backend=self.functions)
        trial_resolution = trial_service_resolution(self.store, evaluation_version=ref, permission_backend=self.functions)
        allocate_evaluation(self.store, ref, runtime, run_id='original')
        admitted = admit_evaluation(self.store, 'original', resolution={'procedure_services': resolution,
            'generator_trial_service': trial_resolution, 'interaction': {'generator_providers': {
                'generator': {'binding': self.generator.binding(self.store), 'description': self.generator.describe()}}}})
        self.manager = GeneratorExecutionManager(self.store, 'original', backend=self.generator, handler=lambda *args: None)
        self.procedure = admitted['procedure_run_id']
        self.gateway = ProcedureServiceGateway(self.store, 'original', services, self.functions)
        self.trial_gateway = GeneratorTrialGateway(self.store, 'original', permission_backend=self.functions)
        reply = self.gateway.dispatch(self.procedure, {'id': 'start', 'method': 'start_generator', 'params': {'participant': 'search'}})
        self.assertEqual(reply['outcome'], 'ok', reply)
        self.actor = reply['value']
        self.manager.tick()
        self.candidate = spec['participants']['reference']

    def execution(self, *, kind):
        with read_database(self.store) as db:
            if kind == 'generator':
                row = db.execute('SELECT execution_id FROM evaluation_executions WHERE submission_id=?', ('generator-program:' + self.actor,)).fetchone()
            else:
                row = db.execute("SELECT execution_id FROM evaluation_executions WHERE json_extract(state_json,'$.status')='failed'").fetchone()
            return audit._read_execution(db, row[0])

    def test_original_generator_provenance_passes_without_provider_execution_and_rejects_corruption(self):
        self.generator.ended.add('generator-program:' + self.actor)
        self.manager.tick()
        execution = self.execution(kind='generator')
        with (patch('subprocess.Popen', side_effect=AssertionError('process')),
              patch('socket.create_connection', side_effect=AssertionError('socket')),
              patch.object(CandidateDockerBackend, '__init__', side_effect=AssertionError('constructor'))):
            with read_database(self.store) as db:
                proof = audit.generator_provenance(db, self.case, execution)
                self.assertEqual(proof['outcome'], 'succeeded')
                for change in ({'submission_id': 'foreign'}, {'cause_journal_id': 'foreign'}, {'input': {}}):
                    with self.assertRaises(ValueError):
                        audit.generator_provenance(db, self.case, {**execution, **change})
        from optpilot._experiment_store import database, transaction
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_computations SET error_json='{}' WHERE purpose='permissions'")
        with read_database(self.store) as db:
            with self.assertRaisesRegex(ValueError, 'permissions evidence'):
                audit.generator_provenance(db, self.case, execution)

    def test_original_failed_feedback_provenance_and_other_completion_rejection(self):
        reply = self.trial_gateway.dispatch(self.actor, {'id': 'slow', 'method': 'submit_trial', 'params': {'request': {
            'submission_id': 'slow', 'candidate': self.candidate, 'instance': self.case['training']}}})
        self.assertEqual(reply['outcome'], 'ok', reply)
        completion = {'status': 'failed', 'measurement_ids': [], 'scores': [], 'error': 'No trial measurement was available.'}
        reply = self.gateway.dispatch(self.procedure, {'id': 'complete', 'method': 'complete_trial',
                                                       'params': {'submission_id': 'slow', 'completion': completion}})
        self.assertEqual(reply['outcome'], 'ok', reply)
        self.assertEqual(reply['value']['error'], 'Trial feedback could not be produced.')
        execution = self.execution(kind='feedback')
        with read_database(self.store) as db:
            proof = audit.feedback_provenance(db, self.case, execution)
            self.assertEqual(proof['completion'], completion)
            with self.assertRaisesRegex(ValueError, 'cancellation case'):
                audit.feedback_provenance(db, {**self.case, 'mode': 'cancel'}, execution)
            with self.assertRaises(ValueError):
                audit.feedback_provenance(db, self.case, {**execution, 'input': {}})
        from optpilot._experiment_store import database, transaction
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_computations SET attempts_json='[]' WHERE purpose='trial_feedback'")
        with read_database(self.store) as db:
            with self.assertRaisesRegex(ValueError, 'original computation'):
                audit.feedback_provenance(db, self.case, execution)


if __name__ == '__main__':
    unittest.main()
