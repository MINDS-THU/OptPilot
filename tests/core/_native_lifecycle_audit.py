"""Read-only native lifecycle audit over explicitly supplied original rows.

No backend constructors, Docker calls, store writes, or receipt synthesis. A
recovered create is distinct from an observed HTTP response. Historical rows
without the original durable dispatch intent remain insufficient evidence.
"""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

from optpilot._content_identity import request_digest
from optpilot._docker_execution_journal import evidence_json
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.docker_execution_backend import DockerExecutionBackend


def require(value, message):
    if not value:
        raise ValueError(message)


def one(values, message):
    require(len(values) == 1, message)
    return values[0]


def provider_snapshot(backend, submission):
    """Read one provider snapshot and preserve hashes of compressed evidence."""
    path = backend.journal.path
    require(path.is_file() and not path.is_symlink(), 'Original provider journal is not an ordinary file')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        original = one(list(db.execute('SELECT * FROM provider')), 'Provider identity is missing or ambiguous')
        require(original['identity'] == backend.backend_id and original['config'] == backend.journal.config,
                'Original provider identity/configuration differs')
        provider = {'identity': original['identity'], 'config': json.loads(original['config']), 'endpoint': json.loads(original['endpoint'])}
        job = None
        if submission is not None:
            row = one(list(db.execute('SELECT * FROM jobs WHERE submission=?', (submission,))), 'Original submission is missing')
            job = {'submission': row['submission'], 'request': json.loads(row['request']), 'data': json.loads(row['data'])}
        evidence = []
        for row in db.execute('SELECT * FROM evidence WHERE submission=? ORDER BY sequence', (submission,)):
            raw = row['value'].encode() if isinstance(row['value'], str) else row['value']
            evidence.append({**dict(row), 'value': json.loads(evidence_json(row['kind'], row['value'])),
                             'original_sha256': hashlib.sha256(raw).hexdigest(), 'original_bytes': len(raw),
                             'original_encoding': 'text' if isinstance(row['value'], str) else 'Z'})
        submissions = {row[0] for row in db.execute('SELECT submission FROM jobs')}
    return provider, job, evidence, submissions


def _backend(kind, provider):
    """Instantiate no providers: only reuse pure profile validation on rows."""
    cls = CandidateDockerBackend if kind == 'candidate' else DockerExecutionBackend
    backend = object.__new__(cls)
    backend.backend_id = provider['identity']
    backend.config = provider['config']['config']
    backend._jobs = Path(backend.config['state_dir']) / 'jobs'
    backend._engine_lock = True
    backend._meter_execution_count = False
    return backend


def expected_intent(provider, job):
    backend = _backend('functions', provider)
    return {'format': 'optpilot.docker.create-intent.v1', 'backend_id': provider['identity'],
            'submission_id': job['submission'], 'name': job['data']['name'],
            'request_digest': request_digest(job['request']),
            'configuration': backend._create_configuration(job['data']['name'], job['request']),
            'endpoint': provider['endpoint']}


def validate_inspection(kind, provider, job, native):
    backend = _backend(kind, provider)
    data, request = job['data'], job['request']
    require(native['Id'] == data['container_id'] and native['Name'] == '/' + data['name'],
            'Original container identity or deterministic name differs')
    marker = 'optpilot.candidate' if kind == 'candidate' else 'optpilot.backend'
    require(native['Config']['Labels'] == {marker: provider['identity'], 'optpilot.request': request_digest(request)},
            'Original ownership labels or request digest differ')
    require(native['Config']['Image'] == request['image_id'] and native['RestartCount'] == 0,
            'Original image or restart count differs')
    backend._engine_reader = SimpleNamespace(inspect_container=lambda identity: deepcopy(native))
    if kind == 'candidate':
        backend._inspect_container({'request': request, **deepcopy(data)})
        leaves = ('source', 'sdk', 'runtime', 'resources')
    else:
        backend._inspect(data['container_id'], request)
        expected = backend._create_configuration(data['name'], request)
        require(all(native['Config'].get(key) == value for key, value in expected.items() if key != 'HostConfig'),
                'Original complete authored container configuration differs')
        for key, value in expected['HostConfig'].items():
            if key not in ('Mounts', 'CapAdd', 'CapDrop', 'SecurityOpt'):
                require(native['HostConfig'].get(key) == value, 'Original authored host configuration differs: ' + key)
        leaves = ('source', 'runtime', 'resources')
    declared = native['HostConfig']['Mounts']
    expected_mounts = [{'Type': 'bind', 'Source': str(backend._jobs / data['name'] / leaf),
                        'Target': '/optpilot/' + leaf, 'ReadOnly': True, 'BindOptions': {'NonRecursive': True}}
                       for leaf in leaves]
    normalized = deepcopy(declared)
    for mount in normalized:
        if mount.get('BindOptions') == {'NonRecursive': True, 'ReadOnlyNonRecursive': True}:
            mount['BindOptions'] = {'NonRecursive': True}
    require(normalized == expected_mounts, 'Original declared mounts differ')


def audit_execution(*, kind, owner, provider, job, execution, evidence, cleanup, authority):
    """Check original rows; return insufficient only for absent recovery proof."""
    require(execution['backend_id'] == provider['identity']
            and execution['evaluation_owner'] == cleanup['evaluation'] == owner
            and execution['submission_id'] == job['submission']
            and execution['backend_execution_id'] == job['data']['container_id'],
            'Provider, Core or Evaluation ownership differs')
    require(job['data']['status'] == execution['state'], 'Core and provider terminal results differ')
    return {**_audit_provider(kind=kind, provider=provider, job=job, evidence=evidence,
                             cleanup=cleanup, authority=authority), 'scope': 'core_and_provider_lifecycle'}


def audit_function_provider(*, provider, job, evidence, cleanup, authority):
    """Audit only a Function provider; make no Evaluation or Core claim."""
    return {**_audit_provider(kind='functions', provider=provider, job=job, evidence=evidence,
                             cleanup=cleanup, authority=authority), 'scope': 'provider_lifecycle'}


def _audit_provider(*, kind, provider, job, evidence, cleanup, authority):
    require(kind in ('candidate', 'functions'), 'Unsupported provider kind')
    data, request = job['data'], job['request']
    identity = data['container_id']
    require(isinstance(identity, str) and re.fullmatch('[0-9a-f]{64}', identity), 'Full native ID is missing')
    prefix = 'optpilot-candidate-' if kind == 'candidate' else 'optpilot-exec-'
    name = prefix + hashlib.sha256((provider['identity'] + '\0' + job['submission']).encode()).hexdigest()
    require(data['name'] == name, 'Deterministic submission name differs')
    require(request['backend_id'] == cleanup['backend_id'] == provider['identity']
            and cleanup['submission_id'] == job['submission'] and cleanup['container_id'] == identity,
            'Provider and cleanup ownership differs')
    require(provider['endpoint'] == authority['binding'] and provider['endpoint']['daemon_id'] == authority['engine']['daemon_id']
            and request['image_id'] == provider['config']['config']['image_id'] == authority['image_id'],
            'Original provider endpoint, daemon or image authority differs')
    require(request['implementation'] == provider['config']['implementation'], 'Provider implementation differs')
    require(data['status'] == cleanup['terminal_execution_proof']
            and data['status']['status'] == 'succeeded' and data['status']['uncertainty'] is False
            and data['status']['backend_execution_id'] == identity and data['result']['status'] == 'available',
            'Core and provider terminal results differ')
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
    validate_inspection(kind, provider, job, cleanup['native_before'])
    validate_inspection(kind, provider, job, cleanup['native_terminal'])
    require(cleanup['native_terminal']['State']['Status'] == 'exited'
            and cleanup['native_terminal']['State']['Running'] is False, 'Original native exit is unconfirmed')
    require(evidence and all(row['submission'] == job['submission'] for row in evidence), 'Evidence submission differs')
    require(all(type(row['sequence']) is int for row in evidence)
            and all(a['sequence'] < b['sequence'] and a['observed_at'] <= b['observed_at'] for a, b in zip(evidence, evidence[1:])),
            'Evidence order differs')
    def select(kind):
        return [row for row in evidence if row['kind'] == kind]

    created = select('create_receipt')
    started = one(select('start_receipt'), 'Original start receipt is missing or ambiguous')
    if kind == 'candidate':
        create = one(created, 'Original Candidate create receipt is missing or ambiguous')
        require(create['value']['returncode'] == started['value']['returncode'] == 0
                and create['sequence'] < started['sequence'], 'Original Candidate lifecycle failed')
        guardian = data['status']['native']['guardian']
        require(guardian['sandbox_empty'] is True and guardian['status'] == 'succeeded'
                and guardian['uncertainty'] is False and guardian['result']['exit_code'] == 0
                and guardian['result'] == data['result']['value']
                and any(row['value'] == guardian and row['sequence'] > started['sequence'] for row in select('guardian_observation')),
                'Original Candidate guardian terminal evidence differs')
        return {'status': 'passed', 'path': 'direct_cli', 'container_id': identity}
    require(started['value'] == {'transport': 'docker_engine', 'http_status': 204, 'container_id': identity},
            'Original Function start receipt differs')
    guardian = one(select('guardian_result'), 'Original Function guardian result is missing or ambiguous')
    require(guardian['sequence'] > started['sequence'] and guardian['value']['value']['exit_code'] == 0
            and guardian['value']['value'] == data['result']['value']
            and guardian['value']['value']['cancelled'] is False and guardian['value']['value']['timed_out'] is False
            and guardian['value']['value']['launch_error'] is None, 'Original Function guardian result differs')
    inspections = select('inspection')
    require(inspections, 'Original native inspections are missing')
    for row in inspections:
        validate_inspection(kind, provider, job, row['value'])
    final = inspections[-1]['value']
    require(data['native'] == final and data['status']['native'] == {
                'created_at': final['Created'], 'image_id': final['Image'], 'state': final['State']},
            'Original saved terminal native state differs from final inspection')
    require(final['State']['Status'] == 'exited' and final['State']['ExitCode'] == 0
            and all(final['State'].get(key) is False for key in ('Running', 'OOMKilled', 'Dead', 'Paused', 'Restarting'))
            and cleanup['native_before']['State'] == cleanup['native_terminal']['State'] == final['State'],
            'Original Function native terminal states are not the same successful exit')
    require(any(row['sequence'] > started['sequence'] and row['sequence'] < guardian['sequence']
                and row['value']['State']['Status'] == 'exited' and row['value']['State']['ExitCode'] == 0
                for row in inspections), 'Original native successful exit is missing')
    if created:
        create = one(created, 'Original Function create receipt is ambiguous')
        require(create['value'] == {'transport': 'docker_engine', 'http_status': 201, 'container_id': identity}
                and create['sequence'] < started['sequence'], 'Original Function create receipt differs')
        require(not select('create_reconciled'), 'Direct creation conflicts with a recovered-creation observation')
        intents = select('create_intent')
        if intents:
            intent = one(intents, 'Original create intent is ambiguous')
            require(intent['value'] == expected_intent(provider, job) and intent['sequence'] < create['sequence'],
                    'Original direct creation intent authority or ordering differs')
        return {'status': 'passed', 'path': 'direct_engine', 'container_id': identity}
    intents, reconciled = select('create_intent'), select('create_reconciled')
    if not intents or not reconciled:
        return {'status': 'insufficient_evidence', 'path': 'recovered_engine', 'container_id': identity,
                'missing': [key for key, rows in [('create_intent', intents), ('create_reconciled', reconciled)] if not rows],
                'http_create_status': None}
    intent = one(intents, 'Original create intent is ambiguous')
    require(intent['value'] == expected_intent(provider, job), 'Original create intent authority differs')
    recovery = one(reconciled, 'Original create reconciliation is ambiguous')
    observation = one([row for row in inspections if row['sequence'] == recovery['value']['inspection_sequence']],
                      'Original reconciliation inspection is missing')
    require(recovery['value'] == {'format': 'optpilot.docker.create-reconciled.v1', 'intent_sequence': intent['sequence'],
            'intent_digest': request_digest(intent['value']), 'inspection_sequence': observation['sequence'],
            'inspection_digest': request_digest(observation['value']), 'container_id': identity}
            and intent['sequence'] < observation['sequence'] < recovery['sequence'] < started['sequence']
            and observation['value']['State']['Status'] == 'created', 'Original recovery ordering or proof binding differs')
    return {'status': 'passed', 'path': 'recovered_engine', 'container_id': identity,
            'http_create_status': None, 'intent_sequence': intent['sequence'], 'inspection_sequence': observation['sequence']}
