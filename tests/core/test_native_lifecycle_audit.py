"""Offline counterexamples for independent original lifecycle auditing."""
from copy import deepcopy
import hashlib
import unittest

from _native_lifecycle_audit import audit_execution, audit_function_provider, expected_intent
from optpilot._content_identity import request_digest


def function_evidence(*, recovered=False):
    provider = {'identity': 'backend-original', 'config': {'implementation': 'implementation-original',
        'config': {'state_dir': '/original/provider', 'image_id': 'sha256:' + 'e' * 64}},
        'endpoint': {'endpoint': 'unix:///original.sock', 'daemon_id': 'original-daemon'}}
    submission, identity = 'function:original', 'a' * 64
    name = 'optpilot-exec-' + hashlib.sha256((provider['identity'] + '\0' + submission).encode()).hexdigest()
    request = {'backend_id': provider['identity'], 'implementation': 'implementation-original',
               'image_id': provider['config']['config']['image_id'], 'input': {'command': ['python3', 'main.py']}}
    value = {'exit_code': 0, 'stdout': 'true', 'stderr': '', 'cancelled': False, 'timed_out': False, 'launch_error': None}
    state = {'backend_execution_id': identity, 'status': 'succeeded', 'uncertainty': False, 'native': {}}
    job = {'submission': submission, 'request': request, 'data': {'name': name, 'container_id': identity,
           'status': state, 'result': {'status': 'available', 'value': value}}}
    intent = expected_intent(provider, job)
    configuration = deepcopy(intent['configuration'])
    host = configuration.pop('HostConfig')
    native = {'Id': identity, 'Name': '/' + name, 'Image': request['image_id'], 'RestartCount': 0,
        'Config': configuration, 'HostConfig': host, 'Created': '2026-01-01T00:00:00Z',
        'State': {'Status': 'exited', 'ExitCode': 0, 'Running': False, 'OOMKilled': False,
                  'Dead': False, 'Paused': False, 'Restarting': False},
        'Mounts': [{'Type': 'bind', 'Source': item['Source'], 'Destination': item['Target'], 'RW': False}
                   for item in host['Mounts']]}
    state['native'] = {'created_at': native['Created'], 'image_id': native['Image'], 'state': deepcopy(native['State'])}
    job['data']['native'] = deepcopy(native)
    execution = {'backend_id': provider['identity'], 'submission_id': submission,
                 'backend_execution_id': identity, 'evaluation_owner': 'owner', 'state': deepcopy(state)}
    cleanup = {'backend_id': provider['identity'], 'submission_id': submission, 'container_id': identity,
        'evaluation': 'owner', 'confirmed_absent': True, 'ownership_verified': True, 'submission_lock_held': True,
        'terminal_execution_proof': deepcopy(state), 'native_before': deepcopy(native), 'native_terminal': deepcopy(native),
        'removal': {'args': ['container', 'rm', identity], 'returncode': 0, 'stdout': identity + '\n', 'stderr': ''},
        'absence': {'args': ['container', 'inspect', '--format', '{{.Id}}', identity], 'returncode': 1,
                    'stdout': '', 'stderr': 'Error: No such container: ' + identity}}
    authority = {'binding': deepcopy(provider['endpoint']), 'engine': {'daemon_id': 'original-daemon'},
                 'image_id': request['image_id']}
    def row(sequence, kind, value):
        return {'submission': submission, 'sequence': sequence, 'observed_at': float(sequence), 'kind': kind, 'value': value}
    created = {**deepcopy(native), 'State': {'Status': 'created', 'ExitCode': 0, 'Running': False}}
    evidence = [row(4, 'start_receipt', {'transport': 'docker_engine', 'http_status': 204, 'container_id': identity}),
                row(5, 'inspection', deepcopy(native)), row(6, 'guardian_result', {'value': value})]
    if recovered:
        observation = row(2, 'inspection', created)
        recovery = {'format': 'optpilot.docker.create-reconciled.v1', 'intent_sequence': 1,
                    'intent_digest': request_digest(intent), 'inspection_sequence': 2,
                    'inspection_digest': request_digest(created), 'container_id': identity}
        evidence[:0] = [row(1, 'create_intent', intent), observation, row(3, 'create_reconciled', recovery)]
    else:
        evidence[:0] = [row(1, 'create_receipt', {'transport': 'docker_engine', 'http_status': 201, 'container_id': identity}),
                        row(2, 'inspection', created)]
    return {'kind': 'functions', 'owner': 'owner', 'provider': provider, 'job': job, 'execution': execution,
            'evidence': evidence, 'cleanup': cleanup, 'authority': authority}


class NativeLifecycleAuditTests(unittest.TestCase):
    def test_provider_only_entry_requires_no_fabricated_core_or_evaluation_rows(self):
        inputs = function_evidence()
        for key in ('execution', 'owner', 'kind'):
            del inputs[key]
        del inputs['cleanup']['evaluation']
        result = audit_function_provider(**inputs)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['scope'], 'provider_lifecycle')
        self.assertNotIn('evaluation', result)
        inputs['cleanup']['backend_id'] = 'foreign'
        with self.assertRaises(ValueError): audit_function_provider(**inputs)

    def test_direct_original_receipts_pass_without_mutating_inputs(self):
        inputs = function_evidence()
        original = deepcopy(inputs)
        result = audit_execution(**inputs)
        self.assertEqual(result['path'], 'direct_engine')
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(inputs, original)

    def test_recovered_original_proofs_pass_without_claiming_http_response(self):
        inputs = function_evidence(recovered=True)
        original = deepcopy(inputs)
        result = audit_execution(**inputs)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['path'], 'recovered_engine')
        self.assertIsNone(result['http_create_status'])
        self.assertEqual(inputs, original)

    def test_historical_recovery_missing_intent_is_insufficient_not_inferred(self):
        inputs = function_evidence(recovered=True)
        inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] not in ('create_intent', 'create_reconciled')]
        result = audit_execution(**inputs)
        self.assertEqual(result['status'], 'insufficient_evidence')
        self.assertEqual(result['missing'], ['create_intent', 'create_reconciled'])
        self.assertIsNone(result['http_create_status'])

    def test_scope_identity_and_owner_mismatch_rejected(self):
        for target, key, value in [('execution', 'evaluation_owner', 'other'), ('execution', 'submission_id', 'other'),
                                    ('cleanup', 'container_id', 'b' * 64), ('provider', 'identity', 'other')]:
            with self.subTest(target=target, key=key):
                inputs = function_evidence()
                inputs[target][key] = value
                with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_configuration_labels_mounts_and_restart_drift_rejected(self):
        changes = [lambda n: n['Config']['Labels'].update({'optpilot.request': '0' * 64}),
                   lambda n: n['Config'].update({'Cmd': ['other']}),
                   lambda n: n['Config'].update({'AttachStdin': True}),
                   lambda n: n['HostConfig'].update({'Privileged': True}),
                   lambda n: n['HostConfig']['Mounts'][0].update({'Source': '/foreign'}),
                   lambda n: n['Mounts'][0].update({'RW': True}),
                   lambda n: n.update({'RestartCount': 1})]
        for mutate in changes:
            inputs = function_evidence()
            mutate(inputs['evidence'][1]['value'])
            with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_ambiguous_missing_or_wrong_direct_receipts_rejected(self):
        inputs = function_evidence()
        inputs['evidence'][0]['value']['http_status'] = 409
        with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        inputs['evidence'].insert(1, deepcopy(inputs['evidence'][0]))
        with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        inputs['evidence'] = [row for row in inputs['evidence'] if row['kind'] != 'start_receipt']
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_recovery_intent_complete_configuration_or_endpoint_mismatch_rejected(self):
        for key, value in [('name', 'wrong'), ('request_digest', '0' * 64), ('configuration', {}), ('endpoint', {})]:
            inputs = function_evidence(recovered=True)
            inputs['evidence'][0]['value'][key] = value
            with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_direct_receipt_cannot_hide_contradictory_intent_or_recovery(self):
        inputs = function_evidence()
        intent = {'submission': inputs['job']['submission'], 'sequence': 0, 'observed_at': 0.,
                  'kind': 'create_intent', 'value': expected_intent(inputs['provider'], inputs['job'])}
        inputs['evidence'].insert(0, intent)
        self.assertEqual(audit_execution(**inputs)['status'], 'passed')
        intent['value']['request_digest'] = '0' * 64
        with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        inputs['evidence'].append({'submission': inputs['job']['submission'], 'sequence': 7, 'observed_at': 7.,
                                   'kind': 'create_reconciled', 'value': {}})
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_recovery_binding_and_order_mismatch_rejected(self):
        for key, value in [('intent_sequence', 5), ('intent_digest', '0' * 64), ('inspection_sequence', 5),
                           ('inspection_digest', '0' * 64), ('container_id', 'b' * 64)]:
            inputs = function_evidence(recovered=True)
            inputs['evidence'][2]['value'][key] = value
            with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence(recovered=True)
        inputs['evidence'][1]['value']['State']['Status'] = 'running'
        inputs['evidence'][2]['value']['inspection_digest'] = request_digest(inputs['evidence'][1]['value'])
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_guardian_or_core_terminal_drift_rejected(self):
        inputs = function_evidence()
        inputs['execution']['state']['status'] = 'failed'
        with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        inputs['evidence'][-1]['value']['value'] = {'exit_code': 1}
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_cleanup_requires_original_full_id_and_absence(self):
        for key in ('removal', 'absence'):
            inputs = function_evidence()
            inputs['cleanup'][key]['args'][-1] = 'foreign'
            with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        inputs['cleanup']['confirmed_absent'] = False
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_cleanup_exit_and_saved_native_must_match_successful_original_inspection(self):
        for where in ('native_before', 'native_terminal'):
            for key, value in [('ExitCode', 1), ('OOMKilled', True), ('Dead', True), ('Paused', True), ('Restarting', True)]:
                inputs = function_evidence()
                inputs['cleanup'][where]['State'][key] = value
                with self.assertRaises(ValueError): audit_execution(**inputs)
        inputs = function_evidence()
        for state in (inputs['job']['data']['status'], inputs['execution']['state'], inputs['cleanup']['terminal_execution_proof']):
            state['native'] = {'state': {'Status': 'running'}}
        with self.assertRaises(ValueError): audit_execution(**inputs)

    def test_successful_guardian_cannot_be_cancelled_or_timed_out(self):
        for key, value in [('cancelled', True), ('timed_out', True), ('launch_error', 'failed launch')]:
            inputs = function_evidence()
            inputs['job']['data']['result']['value'][key] = value
            inputs['evidence'][-1]['value']['value'][key] = value
            with self.assertRaises(ValueError): audit_execution(**inputs)


if __name__ == '__main__':
    unittest.main()
