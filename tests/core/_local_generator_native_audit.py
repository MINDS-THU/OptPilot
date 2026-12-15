"""Read-only, fixture-specific native audit; never execute or normalize outcomes.

The collector uses existing controller/submission locks and read-only snapshots.
The pure audits preserve Generator wire and failed/cancelled states. Candidate's
pure inspection routine is reused only for its shared container isolation rules.
"""
from contextlib import closing
import base64
import hashlib
import json
import math
import re
import sqlite3

from _native_lifecycle_audit import audit_execution, expected_intent, one, provider_snapshot, require, validate_inspection
from interactive_job_shop_fixture import FIXTURE
from optpilot._content_identity import request_digest
from optpilot._evaluation_executions import _owner, _read_execution
from optpilot._evaluation_store import fixed_definition, read_json
from optpilot._evaluation_trial_completion import _feedback_scope, _feedback_computation, _procedure_request
from optpilot._experiment_store import read_database
from optpilot._generator_execution import GeneratorExecutionManager
from optpilot.definition_resources import _read_blob, verify_resource
from optpilot.evaluation_ledger import _actor_view
from optpilot.function_runtime import _diagnostics, _raw_result
from optpilot.sdk.candidate_protocol import program_wire, validate_program_transport


def common(*, kind, owner, provider, job, execution, evidence, cleanup, authority, outcome):
    data, request = job['data'], job['request']
    identity = data['container_id']
    require(isinstance(identity, str) and re.fullmatch('[0-9a-f]{64}', identity), 'Full native ID is missing')
    prefix = 'optpilot-candidate-' if kind == 'generator' else 'optpilot-exec-'
    require(data['name'] == prefix + hashlib.sha256((provider['identity'] + '\0' + job['submission']).encode()).hexdigest(),
            'Deterministic submission name differs')
    require(request['backend_id'] == execution['backend_id'] == cleanup['backend_id'] == provider['identity']
            and execution['evaluation_owner'] == cleanup['evaluation'] == owner
            and execution['submission_id'] == cleanup['submission_id'] == job['submission']
            and execution['backend_execution_id'] == cleanup['container_id'] == identity,
            'Provider, Core, cleanup or Evaluation ownership differs')
    require(provider['endpoint'] == authority['binding'] and provider['endpoint']['daemon_id'] == authority['engine']['daemon_id']
            and request['image_id'] == provider['config']['config']['image_id'] == authority['image_id']
            and request['implementation'] == provider['config']['implementation'], 'Original provider authority differs')
    require(execution['request'] == request and execution['result'] == data['result']
            and data['status'] == execution['state'] == cleanup['terminal_execution_proof']
            and data['status']['status'] == outcome and data['status']['uncertainty'] is False
            and data['status']['backend_execution_id'] == identity and data['result']['status'] == 'available',
            'Original Core/provider request or terminal result differs')
    require(cleanup['confirmed_absent'] is True and cleanup['ownership_verified'] is True
            and cleanup['submission_lock_held'] is True, 'Original cleanup scope is not confirmed')
    require(cleanup['removal']['args'] == ['container', 'rm', identity]
            and cleanup['removal']['returncode'] == 0 and cleanup['removal']['stdout'].strip() == identity
            and not cleanup['removal']['stderr'].strip(), 'Original exact removal is unconfirmed')
    absence = cleanup['absence']
    require(absence['args'] == ['container', 'inspect', '--format', '{{.Id}}', identity]
            and absence['returncode'] != 0 and not absence['stdout'].strip()
            and re.fullmatch(r'(?:Error response from daemon: |Error: )No such (?:container|object): ' + identity,
                             absence['stderr'].strip()), 'Original exact absence is unconfirmed')
    if kind == 'generator':
        require(program_wire(request['input']['start']) == 'generator', 'Original wire is not Generator')
        validate_program_transport(request['input']['start'], direction='outbound', wire='generator')
    # This is only the pure shared isolation validator, not a Candidate outcome audit.
    inspection_kind = 'candidate' if kind == 'generator' else 'functions'
    for native in (cleanup['native_before'], cleanup['native_terminal']):
        validate_inspection(inspection_kind, provider, job, native)
    require(cleanup['native_terminal']['State']['Status'] == 'exited'
            and cleanup['native_terminal']['State']['Running'] is False, 'Original native exit is unconfirmed')
    require(evidence and all(row['submission'] == job['submission'] for row in evidence), 'Evidence submission differs')
    require(all(type(row['sequence']) is int and type(row['observed_at']) in (float, int)
                and math.isfinite(row['observed_at']) for row in evidence)
            and all(a['sequence'] < b['sequence'] and a['observed_at'] <= b['observed_at']
                    for a, b in zip(evidence, evidence[1:])), 'Evidence order differs')
    return lambda name: [row for row in evidence if row['kind'] == name]


def function_creation(provider, job, select):
    """New qualification requires actual intent even on direct response paths."""
    identity = job['data']['container_id']
    start = one(select('start_receipt'), 'Original Function start is missing or ambiguous')
    require(start['value'] == {'transport': 'docker_engine', 'http_status': 204, 'container_id': identity},
            'Original Function start differs')
    intent = one(select('create_intent'), 'Original Function create intent is missing or ambiguous')
    require(intent['value'] == expected_intent(provider, job), 'Original create intent authority differs')
    if select('create_receipt'):
        create = one(select('create_receipt'), 'Original Function create receipt is ambiguous')
        require(create['value'] == {'transport': 'docker_engine', 'http_status': 201, 'container_id': identity}
                and intent['sequence'] < create['sequence'] < start['sequence'] and not select('create_reconciled'),
                'Original direct create conflicts with its intent or recovery')
        path = 'direct_engine'
    else:
        recovery = one(select('create_reconciled'), 'Original Function recovery is missing or ambiguous')
        observed = one([row for row in select('inspection') if row['sequence'] == recovery['value']['inspection_sequence']],
                       'Original recovered inspection is missing or ambiguous')
        require(recovery['value'] == {'format': 'optpilot.docker.create-reconciled.v1', 'intent_sequence': intent['sequence'],
                    'intent_digest': request_digest(intent['value']), 'inspection_sequence': observed['sequence'],
                    'inspection_digest': request_digest(observed['value']), 'container_id': identity}
                and intent['sequence'] < observed['sequence'] < recovery['sequence'] < start['sequence']
                and observed['value']['State']['Status'] == 'created', 'Original recovered create binding differs')
        path = 'recovered_engine'
    return start, path


def audit_generator(*, outcome, **inputs):
    require(outcome in ('succeeded', 'cancelled'), 'Unexpected Generator outcome')
    select = common(kind='generator', outcome=outcome, **inputs)
    data = inputs['job']['data']
    create = one(select('create_receipt'), 'Original Generator create receipt is missing or ambiguous')
    start = one(select('start_receipt'), 'Original Generator start receipt is missing or ambiguous')
    require(create['value'] == start['value'] == {'returncode': 0} and create['sequence'] < start['sequence'],
            'Original Generator lifecycle failed')
    for row in select('inspection'):
        validate_inspection('candidate', inputs['provider'], inputs['job'], row['value'])
    guardian = data['status']['native']['guardian']
    value = data['result']['value']
    require(data['status']['native'] == {'guardian': guardian, 'image_id': inputs['job']['request']['image_id']},
            'Original Generator saved image identity differs')
    require(guardian['status'] == outcome and guardian['uncertainty'] is False and guardian['sandbox_empty'] is True
            and guardian['result'] == value and type(guardian['started_at']) in (float, int)
            and type(guardian['ended_at']) in (float, int) and math.isfinite(guardian['started_at'])
            and math.isfinite(guardian['ended_at']) and guardian['started_at'] <= guardian['ended_at']
            and value['protocol_error'] is None and value['stderr_truncated'] is False
            and value['stderr_bytes'] == len(value['stderr'].encode()), 'Original Generator terminal guardian differs')
    terminal = [row for row in select('guardian_observation') if row['value'] == guardian and row['sequence'] > start['sequence']]
    require(terminal, 'Original Generator terminal guardian observation is missing')
    if outcome == 'succeeded':
        require(value['exit_code'] == 0 and value['cancelled'] is False and guardian['cancel_requested'] is False
                and not data.get('cancel_requested', False) and not select('cancel_intent'),
                'Original successful Generator was cancelled or failed')
    else:
        require(type(value['exit_code']) is int and value['exit_code'] != 0 and value['cancelled'] is True
                and guardian['cancel_requested'] is True and data['cancel_requested'] is True,
                'Original Generator cancellation is not confirmed')
        require(any(a['value'] == {'requested': True} and b['value'] == {'accepted': True}
                    and start['sequence'] < a['sequence'] < b['sequence'] < end['sequence']
                    for a in select('cancel_intent') for b in select('cancel_receipt') for end in terminal),
                'Original accepted cancellation evidence is missing')
    cleanup = inputs['cleanup']
    if cleanup['native_before']['State']['Status'] == 'running':
        proof = cleanup['guardian_terminal_proof']
        require(proof == {'core_state': inputs['execution']['state'], 'job_status': data['status'],
                         'job_result': data['result'], 'live_rpc': guardian, 'submission_lock_held': True},
                'Original live terminal guardian proof differs')
        stop = cleanup['guardian_stop']
        require(stop['args'] == ['container', 'stop', '--timeout', '2', data['container_id']]
                and stop['returncode'] == 0 and stop['stdout'].strip() == data['container_id']
                and not stop['stderr'].strip(), 'Original guardian stop is unconfirmed')
    return {'status': 'passed', 'kind': 'generator', 'outcome': outcome, 'path': 'direct_cli',
            'container_id': data['container_id'], 'child_exit_code': value['exit_code'],
            'guardian_container_exit_code': cleanup['native_terminal']['State']['ExitCode']}


def audit_failed_feedback(**inputs):
    select = common(kind='functions', outcome='failed', **inputs)
    provider, job = inputs['provider'], inputs['job']
    start, path = function_creation(provider, job, select)
    value = job['data']['result']['value']
    _raw_result(value, provider['config']['config']['max_output_bytes'])
    require(value['exit_code'] == 1 and value['stdout'] == '' and value['stderr'].endswith('ValueError: private feedback failure\n')
            and value['stderr'].startswith('Traceback (most recent call last):\n')
            and 'functions.py' in value['stderr'] and 'in feedback' in value['stderr']
            and not any(value[key] for key in ('cancelled', 'timed_out', 'stdout_truncated', 'stderr_truncated'))
            and value['launch_error'] is None, 'Failure differs from the fixed feedback exception')
    guardian = one(select('guardian_result'), 'Original failed Function result is missing or ambiguous')
    require(guardian['value']['value'] == value and guardian['sequence'] > start['sequence'], 'Original failed guardian differs')
    for name in ('stdout', 'stderr'):
        require(base64.b64decode(guardian['value']['raw_' + name + '_base64'], validate=True) == value[name].encode(),
                'Original failed Function raw bytes differ')
    inspections = select('inspection')
    require(inspections, 'Original Function inspections are missing')
    for row in inspections:
        validate_inspection('functions', provider, job, row['value'])
    final = inspections[-1]['value']
    require(job['data']['native'] == final and job['data']['status']['native'] == {
                'created_at': final['Created'], 'image_id': final['Image'], 'state': final['State']},
            'Original failed terminal inspection differs')
    state = final['State']
    require(state['Status'] == 'exited' and state['ExitCode'] == 1
            and all(state.get(key) is False for key in ('Running', 'OOMKilled', 'Dead', 'Paused', 'Restarting'))
            and inputs['cleanup']['native_before']['State'] == inputs['cleanup']['native_terminal']['State'] == state
            and any(start['sequence'] < row['sequence'] < guardian['sequence'] and row['value']['State'] == state
                    for row in inspections), 'Original native failed exit differs')
    return {'status': 'passed', 'kind': 'functions', 'outcome': 'failed', 'path': path,
            'container_id': job['data']['container_id'], 'http_create_status': 201 if path == 'direct_engine' else None}


def source_proof(db, source, directory):
    """Verify whole frozen source directory, not merely a convenient substring."""
    manifest = verify_resource(db, source)
    require(isinstance(manifest, dict), 'Fixed fixture source is not a directory')
    actual = {entry['path']: _read_blob(db, entry['blob']) for entry in manifest['entries'] if entry['kind'] == 'file'}
    expected = {path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob('*')
                if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc'}
    require(actual == expected, 'Frozen source differs from the fixed qualification fixture')
    return {name: hashlib.sha256(value).hexdigest() for name, value in actual.items()}


def generator_provenance(db, case, execution):
    actor_id = one([link['id'] for link in execution['links'] if link['kind'] == 'program_run'], 'Generator actor link differs')
    row = db.execute('SELECT * FROM evaluation_actors WHERE run_id=?', (actor_id,)).fetchone()
    require(row is not None, 'Original Generator actor is missing')
    actor = _actor_view(row)
    resolution = actor['resolution']
    # These two methods only validate rows in the caller's existing snapshot.
    manager = object.__new__(GeneratorExecutionManager)
    manager.run_id = case['run_id']
    run, request = manager._cause(db, resolution['service_journal_id'], {'participant': actor['participant']})
    _procedure_request(db, request['journal_id'], 'start_generator')
    declared = manager._declared(db, run, actor['participant'])
    require(actor['evaluation_run_id'] == case['run_id'] and actor['role'] == 'generator' and actor['managed'] == 0
            and actor['definition_pointer'] == '/spec/program' and actor['participant'] in ('search', 'control')
            and all(actor[key] is None for key in ('binding', 'candidate_run_id', 'measurement_id', 'prepare_index'))
            and actor['run_id'] == 'generator:' + request['journal_id']
            and actor['definition_version'] == declared['definition_version'] and actor['options'] == declared['options']
            and resolution['format'] == 'optpilot.generator.execution.v1'
            and all(resolution.get(key) == value for key, value in declared.items())
            and request['terminal']['outcome'] == 'ok' and request['terminal']['value'] == actor_id,
            'Original Generator actor/start dispatch provenance differs')
    require(execution['submission_id'] == 'generator-program:' + actor_id
            and execution['links'] == [{'kind': 'evaluation_run', 'id': case['run_id']}, {'kind': 'program_run', 'id': actor_id}]
            and execution['cause_journal_id'] == request['journal_id']
            and execution['input'] == manager._input(resolution, actor_id)
            and all(execution[key] == resolution[key] for key in ('prepared', 'backend_binding', 'backend_description')),
            'Original Generator execution differs from its frozen actor')
    outcome = 'succeeded' if case['mode'] == 'success' else 'cancelled'
    require(actor['state']['status'] == outcome and actor['state']['uncertainty'] is False
            and actor['state']['execution_ids'] == [execution['execution_id']], 'Original Generator actor terminal projection differs')
    if outcome == 'cancelled':
        require(actor['participant'] == 'search' and request['progress']['generator_execution']['stop_requested'] is True
                and request['progress']['generator_execution']['drained'] is True, 'Original Generator cancellation progress differs')
        cancel = json.loads((case['state'] / 'cancel.json').read_bytes())
        require(cancel['run_id'] == case['run_id'] and cancel['requested_at'] and cancel['settled_at'], 'Durable original cancellation is unsettled')
        paused_path = one(list((case['root'] / 'attempts').glob('pause-*/paused.json')), 'Original paused attempt is missing or ambiguous')
        paused = json.loads(paused_path.read_bytes())
        require(paused['generator_identities'] == case['original_generator_identities']
                and paused['status']['evaluation']['sealed_at'] is None
                and paused['qualification_cancel_requested'] is False, 'Original paused milestone differs')
        original = one(paused['generator_identities'], 'Original paused Generator identities differ')
        require(all(execution[key] == value for key, value in original.items()), 'Cancellation replaced the original paused execution')
        from _local_generator_native_qualification import CANCEL_PROCEDURE
        evaluation = fixed_definition(db, run['evaluation_version'], 'Evaluation')['spec']
        manifest = verify_resource(db, evaluation['procedure']['source'])
        require(len(manifest['entries']) == 1 and manifest['entries'][0]['path'] == 'procedure.py'
                and manifest['entries'][0]['kind'] == 'file'
                and _read_blob(db, manifest['entries'][0]['blob']) == CANCEL_PROCEDURE.encode(),
                'Original cancellation Procedure source differs')
        procedure = _actor_view(db.execute('SELECT * FROM evaluation_actors WHERE run_id=?', (run['procedure_run_id'],)).fetchone())
        require(procedure['state']['status'] == 'cancelled' and procedure['state']['uncertainty'] is False
                and run['sealed_at'] is not None, 'Original Procedure cancellation is unsettled')
    proof = {'actor': actor, 'start_request': request, 'run_id': run['id'], 'outcome': outcome,
             'source_sha256': source_proof(db, resolution['program']['source'], FIXTURE / 'generator-evaluation/generator')}
    return proof


def feedback_provenance(db, case, execution):
    require(case['mode'] == 'success', 'Unexpected failed Function in cancellation case')
    scope = _feedback_scope(db, execution['cause_journal_id'])
    journal, run, permission, attempt, frozen, grant = scope
    computation = dict(_feedback_computation(db, scope))
    trial = db.execute('SELECT * FROM evaluation_trial_submissions WHERE submission_id=? AND evaluation_run_id=?',
                       ('slow', case['run_id'])).fetchone()
    require(trial is not None, 'Original slow trial is missing')
    completion = read_json(db, frozen['completion_blob'])
    value = read_json(db, frozen['feedback_input_blob'])
    require(run['id'] == case['run_id'] and frozen['participant'] == 'search' and attempt['submission_id'] == 'slow'
            and attempt['feedback_succeeded'] == 0 and completion == {'status': 'failed', 'measurement_ids': [], 'scores': [],
                                                                    'error': 'No trial measurement was available.'}
            and value['submission_id'] == 'slow' and value['status'] == 'failed'
            and value['candidate'] == trial['candidate_version'] and value['instance'] == trial['instance_version']
            and value['instance'] == case['training'] and value['measurements'] == value['records'] == value['scores'] == []
            and grant['feedback']['command'] == ['python3', 'functions.py', 'feedback'], 'Fixed expected feedback failure provenance differs')
    require(execution['input'] == {**grant['feedback'], 'stdin': value, 'resources': []}
            and execution['backend_binding'] == permission['backend_binding']
            and execution['backend_description'] == permission['backend_description']
            and json.loads(computation['attempts_json']) == [execution['execution_id']]
            and computation['finished_at'] is not None and computation['output_blob'] is None,
            'Expected feedback execution differs from the original computation')
    error = json.loads(computation['error_json'])
    require(error['code'] == 'nonzero_exit' and error['execution_id'] == execution['execution_id']
            and error['diagnostics'] == _diagnostics(execution['result']['value'], 65536), 'Original feedback diagnostic binding differs')
    return {'computation': computation, 'request': journal, 'completion': completion, 'input': value,
            'source_sha256': source_proof(db, grant['feedback']['source'], FIXTURE / 'generator-evaluation/function')}


def cleanup_proof(receipt, kind, backend_id, submission):
    item = one([item for item in receipt['containers'] if item['kind'] == kind and item['backend_id'] == backend_id
                and item['submission_id'] == submission], 'Original cleanup coverage differs')
    if item.get('prior_exact_removal_confirmed'):
        prior = one([prior for prior in receipt['previous_removals'] if prior['backend_id'] == backend_id
                     and prior['submission_id'] == submission and 'removal' in prior], 'Original removal receipt is missing')
        require(item['container_id'] == prior['container_id'] and item['evaluation'] == prior['evaluation']
                and item['terminal_execution_proof'] == prior['terminal_execution_proof'] and item['confirmed_absent'] is True,
                'Retried removal no longer matches the original proof')
        return prior
    return item



def procedure_provenance(db, case, run, rows, cleanup):
    """Cover the one trusted Procedure execution separately from container audits."""
    backend = case['providers']['procedure']
    row = one([row for row in rows if row['backend_id'] == backend.backend_id], 'Original Procedure execution coverage differs')
    execution = _read_execution(db, row['execution_id'])
    owner = _owner(db, execution['links'], execution['cause_journal_id'], execution['execution_id'])[1]
    identity = run['procedure_run_id']
    submission = 'procedure:' + identity
    original = one(cleanup['procedures'], 'Original Procedure cleanup coverage differs')
    outcome = 'succeeded' if case['mode'] == 'success' else 'cancelled'
    saved, later = execution['state'], original['state']
    require(saved.keys() == later.keys() and all(saved[key] == later[key] for key in saved if key != 'native')
            and saved['native'].keys() == later['native'].keys()
            and all(saved['native'][key] == later['native'][key] for key in saved['native'] if key != 'broker_alive')
            and type(saved['native']['broker_alive']) is bool and later['native']['broker_alive'] is False,
            'Original Procedure terminal observation changed beyond confirmed broker exit')
    require(owner == case['run_id'] and execution['submission_id'] == original['submission'] == submission
            and execution['backend_execution_id'] == original['native_id']
            and execution['links'] == [{'kind': 'evaluation_run', 'id': case['run_id']}, {'kind': 'program_run', 'id': identity}]
            and execution['state']['status'] == outcome and execution['state']['uncertainty'] is False,
            'Original Procedure ownership or terminal receipt differs')
    path = backend.store.path
    require(path.is_file() and not path.is_symlink(), 'Original Procedure journal is not an ordinary file')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as provider_db:
        provider_db.row_factory = sqlite3.Row
        provider_db.execute('PRAGMA query_only=ON')
        provider_db.execute('BEGIN')
        provider = one(list(provider_db.execute('SELECT * FROM provider')), 'Original Procedure provider is ambiguous')
        require((provider['identity'], provider['binding']) == (backend.backend_id, backend.store.binding),
                'Original Procedure provider authority differs')
        job = dict(one(list(provider_db.execute('SELECT * FROM runs')), 'Original Procedure provider run coverage differs'))
    data = json.loads(job['data'])
    state = execution['state']['native']
    require(job['submission'] == submission and job['program_run_id'] == identity and job['native_id'] == execution['backend_execution_id']
            and json.loads(job['request']) == execution['request'] and job['phase'] == state['phase'] == 'terminal'
            and data['status'] == outcome and state['host'] == 'trusted_local_developer'
            and all(state[key] == job[key] for key in ('accepted_at', 'started_at', 'ended_at'))
            and all(state[key] == data[key] for key in ('broker_pid', 'child_pid', 'exit_code', 'protocol_error')),
            'Original Procedure provider terminal state differs')
    provenance = json.loads(run['resolution_json'])['interaction']
    evaluation = fixed_definition(db, run['evaluation_version'], 'Evaluation')['spec']
    require(execution['backend_binding'] == provenance['procedure_backend']
            and execution['backend_description'] == provenance['procedure_description']
            and execution['input']['program'] == evaluation['procedure']
            and execution['input']['start'] == {'type': 'program_started', 'program_run_id': identity, 'role': 'procedure',
                'options': evaluation['procedure_options'], 'evaluation': evaluation}, 'Original Procedure fixed input differs')
    result = execution['result']
    require(result['status'] == 'available' and result['value']['protocol_error'] is None
            and result['value']['exit_code'] == data['exit_code']
            and data['cancelled'] is (outcome == 'cancelled') and result['value']['cancelled'] is (outcome == 'cancelled')
            and (data['exit_code'] == 0 if outcome == 'succeeded' else type(data['exit_code']) is int and data['exit_code'] != 0),
            'Original Procedure result differs')
    return {'execution': execution, 'cleanup': original, 'provider_identity': provider['identity'],
            'status': 'passed', 'scope': 'trusted_procedure_terminal', 'outcome': outcome}


def audit_case(case, cleanup, persist):
    """Called after physical cleanup, while the original controller lock is held."""
    require(cleanup['confirmed'] is True, 'Physical cleanup must finish before lifecycle auditing')
    report = {'status': 'running', 'executions': [], 'errors': [], 'coverage': {}}
    with read_database(case['store']) as db:
        run = db.execute('SELECT * FROM evaluation_runs WHERE id=?', (case['run_id'],)).fetchone()
        require(run is not None and run['sealed_at'] is not None and run['evaluation_version'] == case['evaluation_ref'],
                'Original fixed Evaluation is not sealed')
        fixed_definition(db, run['evaluation_version'], 'Evaluation')
        rows = list(db.execute('SELECT execution_id,backend_id,submission_id FROM evaluation_executions'))
        allowed = {case['providers'][kind].backend_id for kind in ('generator', 'functions', 'procedure')}
        require(len(allowed) == 3 and all(row['backend_id'] in allowed for row in rows), 'Unexpected Core provider execution')
        procedure = procedure_provenance(db, case, run, rows, cleanup)
        persist('procedure-provenance.json', procedure)
        report['procedure'] = procedure
        require(all(item['kind'] in ('generator', 'functions') for item in cleanup['containers']),
                'Unexpected cleanup provider kind')
        failed_feedback, generators = 0, []
        for kind in ('generator', 'functions'):
            backend = case['providers'][kind]
            selected = [row for row in rows if row['backend_id'] == backend.backend_id]
            required = {row['submission_id'] for row in selected}
            clean_items = [item for item in cleanup['containers'] if item['kind'] == kind]
            clean = {item['submission_id'] for item in clean_items}
            _, _, _, submissions = provider_snapshot(backend, None)
            require(required == clean == submissions and required and len(required) == len(selected) == len(clean_items),
                    'Original provider, Core and cleanup coverage differs')
            report['coverage'][kind] = sorted(required)
            for row in selected:
                result = {'kind': kind, 'execution_id': row['execution_id'], 'submission_id': row['submission_id'], 'status': 'failed'}
                try:
                    with backend.journal.lock(row['submission_id']):
                        provider, job, evidence, submissions = provider_snapshot(backend, row['submission_id'])
                        require(submissions == required, 'Original provider and Core coverage differs')
                        execution = _read_execution(db, row['execution_id'])
                        execution['evaluation_owner'] = _owner(db, execution['links'], execution['cause_journal_id'], execution['execution_id'])[1]
                        inputs = {'owner': case['run_id'], 'provider': provider, 'job': job, 'execution': execution,
                                  'evidence': evidence, 'cleanup': cleanup_proof(cleanup, kind, backend.backend_id, row['submission_id']),
                                  'authority': case['authorities'][kind].expected}
                        proof = None
                        if kind == 'generator':
                            proof = generator_provenance(db, case, execution)
                            generators.append(proof['actor']['participant'])
                        elif execution['state']['status'] == 'failed':
                            proof = feedback_provenance(db, case, execution)
                            failed_feedback += 1
                        persist(row['execution_id'] + '-input.json', {'inputs': inputs, 'provenance': proof})
                        if kind == 'generator':
                            result.update(audit_generator(outcome=proof['outcome'], **inputs))
                        elif execution['state']['status'] == 'failed':
                            result.update(audit_failed_feedback(**inputs))
                        else:
                            select = common(kind='functions', outcome='succeeded', **inputs)
                            function_creation(provider, job, select)
                            result.update(audit_execution(kind='functions', **inputs), outcome='succeeded')
                        require(result['status'] == 'passed', 'Original lifecycle evidence did not pass')
                except BaseException as error:
                    result['error'] = f'{type(error).__name__}: {error}'
                    report['errors'].append(row['execution_id'] + ': ' + result['error'])
                persist(row['execution_id'] + '-result.json', result)
                report['executions'].append(result)
        require(sorted(generators) == (['control', 'search'] if case['mode'] == 'success' else ['search']), 'Generator coverage differs')
        require(failed_feedback == (1 if case['mode'] == 'success' else 0), 'Expected failed feedback coverage differs')
    report['status'] = 'failed' if report['errors'] else 'passed'
    return report
