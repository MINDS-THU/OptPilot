"""Thin CLI lifecycle audit and independent read-only cleanup authority.

The batch deployment does not enable nativeEngineReads. Never translate its
actual CLI receipts into HTTP responses or mutate its frozen provider options.
"""
import base64
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
import re
import stat

from _native_lifecycle_audit import expected_intent, one
from _simcraft_shared_native_guard import DockerAuthority, require
from optpilot._content_identity import request_digest
from optpilot._native_docker_engine import NativeDockerEngine
from optpilot.docker_execution_backend import DockerExecutionBackend


class CLIAuthority(DockerAuthority):
    """Reuse exact cleanup guard with a separate read-only Engine connection."""
    def __init__(self, backend):
        self.backend, self.reader = backend, None
        self.expected = self.snapshot()

    def snapshot(self):
        backend = self.backend
        backend._connect()
        binding = backend.journal.endpoint_identity()
        require(set(binding) == {'endpoint', 'daemon_id'} and backend._engine_lock is None,
                'Expected the unchanged CLI provider binding.')
        if self.reader is None:
            self.reader = NativeDockerEngine(binding['endpoint'], expected_daemon_id=binding['daemon_id'])
        identity = asdict(self.reader.identity())
        socket = Path(binding['endpoint'].removeprefix('unix://')).resolve(strict=True)
        info = socket.stat()
        require(stat.S_ISSOCK(info.st_mode) and identity['endpoint'] == 'unix://' + str(socket)
                and identity['daemon_id'] == binding['daemon_id'], 'CLI/read-only Engine authority differs.')
        image = self.reader.inspect_image(backend.config['image_id'])
        require(image['Id'] == backend.config['image_id'], 'Immutable image changed.')
        return {'binding': binding, 'engine': identity, 'socket': [info.st_dev, info.st_ino],
                'image_id': image['Id'], 'image': image}

    def close(self):
        if self.reader is not None:
            self.reader.close()


def audit_cli_execution(*, owner, provider, job, execution, evidence, cleanup, authority):
    """Pure original-row audit. Successful CLI and recovered-create paths differ."""
    data, request = job['data'], job['request']
    identity = data['container_id']
    require(isinstance(identity, str) and re.fullmatch('[0-9a-f]{64}', identity), 'Full container ID missing.')
    require(execution['evaluation_owner'] == cleanup['evaluation'] == owner
            and execution['backend_id'] == provider['identity'] == cleanup['backend_id']
            and execution['submission_id'] == job['submission'] == cleanup['submission_id']
            and execution['backend_execution_id'] == cleanup['container_id'] == identity,
            'Original ownership differs.')
    require(execution['request'] == request and execution['result'] == data['result']
            and execution['state'] == data['status'] == cleanup['terminal_execution_proof']
            and data['status']['status'] == 'succeeded' and data['status']['uncertainty'] is False
            and data['result']['status'] == 'available', 'Original terminal results differ.')
    require(provider['endpoint'] == authority['binding']
            and provider['endpoint']['daemon_id'] == authority['engine']['daemon_id']
            and request['image_id'] == authority['image_id'] == provider['config']['config']['image_id']
            and request['implementation'] == provider['config']['implementation'], 'Original authority differs.')
    require(cleanup['confirmed_absent'] and cleanup['ownership_verified'] and cleanup['submission_lock_held'],
            'Exact terminal cleanup missing.')
    removal, absence = cleanup['removal'], cleanup['absence']
    require(removal['args'] == ['container', 'rm', identity] and removal['returncode'] == 0
            and removal['stdout'].strip() == identity and not removal['stderr'].strip(), 'Exact removal differs.')
    require(absence['args'] == ['container', 'inspect', '--format', '{{.Id}}', identity]
            and absence['returncode'] != 0 and not absence['stdout'].strip()
            and re.fullmatch(r'(?:Error response from daemon: |Error: )No such (?:container|object): ' + identity,
                             absence['stderr'].strip()), 'Original absence not confirmed.')
    require(evidence and all(row['submission'] == job['submission'] for row in evidence)
            and all(a['sequence'] < b['sequence'] and a['observed_at'] <= b['observed_at']
                    for a, b in zip(evidence, evidence[1:])), 'Evidence ordering differs.')
    select = lambda kind: [row for row in evidence if row['kind'] == kind]
    intent = one(select('create_intent'), 'One durable create intent required.')
    require(intent['value'] == expected_intent(provider, job), 'Original create intent differs.')
    start = one(select('start_receipt'), 'One original CLI start receipt required.')

    def cli_success(row):
        value = row['value']
        return (set(value) == {'returncode', 'stdout_base64', 'stderr_base64', 'stderr_bytes'}
                and value['returncode'] == 0 and value['stderr_bytes'] == 0
                and base64.b64decode(value['stdout_base64'], validate=True).decode().strip() == identity
                and base64.b64decode(value['stderr_base64'], validate=True) == b'')

    require(cli_success(start), 'Original CLI start did not confirm the full ID.')
    created = select('create_receipt')
    require(len(created) <= 1, 'Multiple create receipts.')
    path = 'direct_cli'
    if created and cli_success(created[0]):
        require(intent['sequence'] < created[0]['sequence'] < start['sequence'], 'Direct CLI creation order differs.')
    else:
        path = 'recovered_cli_create'
        # The provider may retain a nonzero/empty CLI response while a later
        # bound inspection confirms the same original creation. No replay.
        require(not created, 'Non-successful recorded CLI create requires separate review.')
        recovered = one(select('create_reconciled'), 'Missing original recovery evidence.')
        value = recovered['value']
        observed = one([row for row in select('inspection') if row['sequence'] == value['inspection_sequence']],
                       'Recovered inspection missing.')
        require(value == {'format': 'optpilot.docker.create-reconciled.v1', 'intent_sequence': intent['sequence'],
            'intent_digest': request_digest(intent['value']), 'inspection_sequence': observed['sequence'],
            'inspection_digest': request_digest(observed['value']), 'container_id': identity}
            and intent['sequence'] < observed['sequence'] < recovered['sequence'] < start['sequence'],
            'Recovered CLI binding differs.')
    backend = object.__new__(DockerExecutionBackend)
    backend.backend_id, backend.config = provider['identity'], provider['config']['config']
    backend._jobs, backend._meter_execution_count = Path(backend.config['state_dir']) / 'jobs', True
    backend._engine_lock = True
    for native in [row['value'] for row in select('inspection')] + [cleanup['native_before'], cleanup['native_terminal']]:
        backend._engine_reader = type('Reader', (), {'inspect_container': lambda self, key, n=native: deepcopy(n)})()
        require(native['Id'] == identity and native['Name'] == '/' + data['name'], 'Original native ID/name differs.')
        backend._inspect(identity, request)
    guardian = one(select('guardian_result'), 'Original guardian result missing.')
    result = data['result']['value']
    final = select('inspection')[-1]
    require(final['value'] == data['native'] and intent['sequence'] < start['sequence'] < final['sequence']
            and guardian['sequence'] > start['sequence'] and guardian['value']['value'] == result
            and result['exit_code'] == 0 and result['cancelled'] is False and result['timed_out'] is False
            and result['launch_error'] is None, 'Original guardian/inspection outcome differs.')
    state = data['native']['State']
    require(state == cleanup['native_before']['State'] == cleanup['native_terminal']['State']
            and state['Status'] == 'exited' and state['ExitCode'] == 0
            and all(state.get(key) is False for key in ('Running', 'OOMKilled', 'Dead', 'Paused', 'Restarting')),
            'Original native exit differs.')
    count = [item for item in data['result']['usage'] if item['meter'] == 'docker_execution_count']
    require(count == [{'cost_id': provider['identity'] + ':' + identity + ':docker_execution_count',
                     'meter': 'docker_execution_count', 'amount': 1, 'record_ids': []}], 'Final native count differs.')
    require(request['execution_count_limits'] == {'admission': 1, 'hard': 1}, 'Per-execution grants differ.')
    return {'status': 'passed', 'path': path, 'container_id': identity, 'metered_executions': 1}
