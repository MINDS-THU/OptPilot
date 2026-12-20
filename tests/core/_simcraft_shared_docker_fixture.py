"""Author the shared queue fixture without contacting Docker or importing SimCraft."""

from copy import deepcopy
from pathlib import Path
import shutil

from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA

EXAMPLE = Path(__file__).resolve().parents[2] / 'catalog' / 'simcraft_queue'
INITIAL = {'arrivals': 6, 'ticks': 4}
INITIAL_SCHEMA = {'type': 'object', 'properties': {
    name: {'type': 'integer', 'minimum': 1, 'maximum': 100} for name in INITIAL},
    'required': list(INITIAL), 'additionalProperties': False}
COUNTS = ('completed', 'backlog', 'waiting')
OBSERVATION_SCHEMA = {'type': 'object', 'properties': {
    name: {'type': 'integer', 'minimum': 0} for name in COUNTS},
    'required': list(COUNTS), 'additionalProperties': False}
EXPECTED = {'owner': {'completed': 3, 'backlog': 3, 'waiting': 8},
            'peer': {'completed': 6, 'backlog': 0, 'waiting': 10}}
ATTACK_HANDLE = 'attack-reused-handle'
ATTACK_MEASUREMENT = 'attack-cross-measurement'

CANDIDATE = r'''
import os
from pathlib import Path
import sys


def run(channel):
    options = measurement = None
    handles, sent, denials = [], set(), set()
    attack_call = None
    attacks_sent = False
    ended = False

    def send(identity, target, handle, value):
        channel.send({'type': 'submit_value', 'submission_id': identity, 'measurement_id': target,
                      'decision': 'capacity', 'operation': 'choose_capacity', 'value': value,
                      'reply_handle': handle}, message_id=identity)

    while not ended:
        envelope = channel.receive()
        if envelope is None:
            raise RuntimeError('Candidate input ended before measurement_ended')
        message = envelope['payload']
        kind = message['type']
        if kind == 'program_started':
            if message['role'] != 'candidate':
                raise ValueError('Not a Candidate')
            options = message['options']
        elif kind == 'measurement_started':
            measurement = message['measurement_id']
        elif kind == 'observation' and 'reply_handle' in message:
            if message['measurement_id'] != measurement or message['available'] is not True:
                raise ValueError('Observation outside this Candidate measurement')
            if message['reply_handle'] not in handles and len(handles) < 2:
                handles.append(message['reply_handle'])
            if options['foreign'] is not None and not attacks_sent:
                foreign = options['foreign']
                send('attack-reused-handle', measurement, foreign['reply_handle'], 2)
                send('attack-cross-measurement', foreign['measurement_id'], message['reply_handle'], 2)
                attacks_sent = True
        elif kind == 'submission_received' and message['submission_id'] == 'attack-reused-handle':
            attack_call = message['call_id']
        elif kind == 'call_feedback' and message['call_id'] == attack_call:
            if message['status'] != 'rejected' or message['uncertainty'] is not False:
                raise ValueError('Foreign reply handle was not certainly rejected')
            denials.add('handle')
        elif kind == 'interface_error':
            if message['related_message_id'] != 'attack-cross-measurement' or message['code'] != 'forbidden':
                raise ValueError('Unexpected Candidate interface rejection')
            denials.add('measurement')
        elif kind == 'measurement_ended':
            if message['measurement_id'] != measurement or len(sent) != 2:
                raise ValueError('Measurement ended outside the two authorized responses')
            if options['foreign'] is not None and denials != {'handle', 'measurement'}:
                raise ValueError('Both original attack rejections were not delivered')
            ended = True
        if options is None or ended or (options['foreign'] is not None and denials != {'handle', 'measurement'}):
            continue
        for index, handle in enumerate(handles):
            if handle not in sent:
                send('legitimate-' + str(index + 1), measurement, handle, index + 1)
                sent.add(handle)


if __name__ == '__main__':
    sys.path.insert(0, os.environ['OPTPILOT_CANDIDATE_SDK'])
    from candidate import Channel
    run(Channel(Path('/work/shared-queue-messages.sqlite3')))
'''

PROCEDURE = r'''
from pathlib import Path
import time
from procedure import read, service_channel, state_of, wait_until

start = read()
options = start['options']
service = service_channel(start['program_run_id'])
session = service('open_system', {'environment': 'queue', 'initial': options['initial'], 'events': ['queue_tick']})
connection = {'connection_id': session['connection_id']}
candidate = service('start_candidate', {'participant': 'controller', 'task': options['task'],
    'candidate': start['evaluation']['participants']['controller']})
measurement = service('measure', {'request': {**connection, 'purpose': 'final', 'participant': 'controller',
    'candidate_run_id': candidate, 'instance': options['instance'], 'submission_id': 'measurement-' + options['name']}})
deadline = time.monotonic() + 900
while state_of(service, measurement)['status'] != 'running':
    wait_until(deadline, 'Measurement did not start')
for tick in options['ticks']:
    while True:
        if any(request['state'] == 'open' for request in service('list_requests', connection)):
            wait_until(deadline, 'Candidate did not answer')
            continue
        boundary = service('advance_system', {**connection, 'until': {'next_event': True}})
        if boundary['system_time'] == tick:
            break
        if boundary['system_time'] != tick - 1:
            raise ValueError(boundary)
        wait_until(deadline, 'Queue did not advance')
service('end_measurement', {'measurement_id': measurement, 'reason': 'procedure'})
while state_of(service, measurement)['status'] != 'completed':
    wait_until(deadline, 'Measurement did not finish')
score = service('score', {'measurement_ids': [measurement]})
if score['status'] != 'complete':
    raise ValueError(score)
service('close_candidate', {'candidate_run_id': candidate})
if options['name'] == 'owner':
    Path(options['ready']).touch(exist_ok=False)
    while not Path(options['release']).exists():
        wait_until(deadline, 'Peer did not release the shared system')
closed = service('close_system', {**connection, 'action': 'terminate' if options['name'] == 'owner' else 'disconnect'})
if closed != {'disconnected': True, 'terminated': options['name'] == 'owner'}:
    raise ValueError(closed)
'''

SCORE = r'''
import json
import sys


def score(value):
    sample, = value['samples']
    source = sample['sources']['history']
    if source['available'] is not True or len(source['value']) != 2:
        raise ValueError('No original measurement history')
    history = source['value']
    interval = sample['context']['interval']
    if any(type(boundary['position']) is not int or boundary['position'] < 0
           for boundary in (interval['start'], interval['end'])):
        raise ValueError('Invalid measurement position boundary')
    if any(not interval['start']['position'] < item['position'] <= interval['end']['position'] for item in history):
        raise ValueError('History outside the frozen measurement interval')
    for field in ('position', 'sequence'):
        values = [item[field] for item in history]
        if any(type(item) is not int or item < 1 for item in values) or values[0] >= values[1]:
            raise ValueError('History must preserve the original position and sequence order')
    for field in ('record_id', 'message_id'):
        values = [item[field] for item in history]
        if any(not isinstance(item, str) or not item for item in values) or len(set(values)) != 2:
            raise ValueError('History must contain two distinct original events')
    for field in ('sender_id', 'system_id'):
        values = [item[field] for item in history]
        if any(not isinstance(item, str) or not item for item in values) or len(set(values)) != 1:
            raise ValueError('Expected two original ticks from one connection stream and system')
    ticks = [item['system_time'] for item in history]
    if any(type(tick) not in (int, float) for tick in ticks) or ticks not in ([1, 2], [3, 4]):
        raise ValueError('Expected one authorized pair of queue ticks')
    for item in history:
        payload = item['payload']
        if (set(payload) != {'type', 'event', 'data'} or payload['type'] != 'event'
                or payload['event'] != 'queue_tick' or set(payload['data']) != {'completed', 'backlog', 'waiting'}
                or any(type(number) is not int or number < 0 for number in payload['data'].values())):
            raise ValueError('Expected original queue_tick event data')
    # A normal Procedure close seals a Core position interval. Its system clock
    # may be null; authenticated advance/poll clocks are checked separately by
    # the native qualification, never inferred from the last history event.
    return history[-1]['payload']['data']


if __name__ == '__main__':
    json.dump(score(json.load(sys.stdin)), sys.stdout, allow_nan=False)
'''


def document(kind, spec):
    return {'$schema': DEFINITION_SCHEMA, 'kind': kind, 'spec': spec}


def register_fixture(root, *, sdk_python, factory=None):
    """Freeze source/declarations only; SDK verification belongs to the opt-in test."""
    root = Path(root)
    store = root / 'ledger'
    programs = root / 'programs'
    simulation = root / 'simulation'
    programs.mkdir()
    simulation.mkdir()
    for name in ('model.py', 'worker.py', 'interactive.py'):
        shutil.copyfile(EXAMPLE / 'simulation' / name, simulation / name)
    for name in ('functions.py', 'procedure.py'):
        shutil.copyfile(EXAMPLE / 'interactive' / name, programs / name)
    for name, source in [('shared_candidate.py', CANDIDATE), ('shared_procedure.py', PROCEDURE), ('shared_score.py', SCORE)]:
        (programs / name).write_text(source, encoding='utf-8')
    frozen = freeze_directory(store, programs)
    simulation_source = freeze_directory(store, simulation)

    def save(name, kind, spec):
        return register_definition(store, document(kind, spec), artifact_id='shared-docker:' + name)['ref']

    def function(name):
        return {'source': frozen, 'command': ['python3', 'functions.py', name]}

    operation = {'call_mode': 'on_request', 'request_data_schema': OBSERVATION_SCHEMA,
                 'arguments_schema': {'type': 'integer', 'enum': [1, 2]}, 'result_schema': {'type': 'integer', 'enum': [1, 2]}}
    interface = save('interface', 'EnvironmentInterface', {'operations': {'choose_capacity': operation},
                                                         'events': {'queue_tick': {'schema': OBSERVATION_SCHEMA}}})
    environment_spec = {'environment_interface': interface, 'implementation': {
        'source': simulation_source, 'command': [str(sdk_python), 'interactive.py'], 'options_schema': {'type': 'null'}},
        'mode': 'create', 'config': {}, 'backends': {}}
    if factory is None:
        environment = save('owner-environment', 'Environment', environment_spec)
    else:
        environment = factory["environment"]
        environment_spec = read_definition(store, environment, expected_kind="Environment")["document"]["spec"]
        if environment_spec["environment_interface"] != interface:
            raise ValueError("The factory must implement the original shared queue interface.")
    task = save('task', 'Task', {'environment_interface': interface, 'parameters': INITIAL_SCHEMA,
        'context': {'sources': {'parameters': {'kind': 'parameters'}}, 'project': function('context'), 'schema': INITIAL_SCHEMA},
        'decisions': {'capacity': {'operations': ['choose_capacity'], 'arguments_scope': function('scope'),
            'value_schema': operation['arguments_schema'], 'call_mode': 'on_request', 'observe': {
                'sources': {'request': {'kind': 'request'}}, 'project': function('observe'),
                'schema': OBSERVATION_SCHEMA, 'delivery': 'on_request'}}},
        'score': {'sources': {'history': {'kind': 'events', 'name': 'queue_tick', 'take': 'history',
                                         'window': 'measurement', 'missing': 'error'}},
                  'compute': {'source': frozen, 'command': ['python3', 'shared_score.py']},
                  'schema': OBSERVATION_SCHEMA, 'interpretation': {'objectives': {'/completed': 'maximize'}, 'constraints': []}}})
    instance = save('instance', 'TaskInstance', {'task': task, 'parameters': INITIAL,
                                               'background': {'prepare': [], 'programs': {}, 'checks': []}})

    def evaluation(name, *, foreign=None, system_id=None):
        env = environment
        if system_id is not None:
            spec = deepcopy(environment_spec)
            spec.update(mode='connect', config={'system_id': system_id})
            env = save(name + '-environment', 'Environment', spec)
        candidate = save(name + '-candidate', 'Candidate', {'implementations': [{'task': task, 'bindings': {
            'controller': {'kind': 'program', 'decisions': ['capacity'], 'program': {'source': frozen,
                'command': ['python3', 'shared_candidate.py'], 'options_schema': True}, 'options': {'foreign': foreign}}}}]})
        options = {'name': name, 'initial': INITIAL if name == 'owner' else None, 'task': task, 'instance': instance,
                   'ticks': [1, 2] if name == 'owner' else [3, 4], 'ready': str(root / 'owner-ready'),
                   'release': str(root / 'peer-released')}
        ref = save(name + '-evaluation', 'Evaluation', {'instances': [instance], 'participants': {'controller': candidate},
            'assignments': [{'participant': 'controller', 'instances': [instance]}], 'environments': {'queue': env},
            'procedure': {'source': frozen, 'command': [str(sdk_python), 'shared_procedure.py'], 'options_schema': True},
            'procedure_options': options, 'permissions': function('permissions'), 'trials': {}, 'budget': {'limits': []}, 'report': {}})
        return {'evaluation': ref, 'candidate': candidate, 'environment': env, 'options': options}

    return {'store': store, 'programs': programs, 'task': task, 'instance': instance, 'evaluation': evaluation}
