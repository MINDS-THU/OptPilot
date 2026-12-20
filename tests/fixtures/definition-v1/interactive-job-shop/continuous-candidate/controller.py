"""A message-handshaked consumer of continuous requests and proactive updates."""
import json
import os
import sys

sys.path.insert(0, os.environ['OPTPILOT_CANDIDATE_SDK'])
from candidate import Channel


class ReplayInput:
    def __init__(self, source):
        self.source, self.last_line = source, None
        self.expected, self.blocked_handle, self.on_replay = None, None, None

    def readline(self, limit):
        line = self.source.readline(limit)
        self.last_line = line
        if line and self.blocked_handle is not None:
            payload = json.loads(line)['payload']
            if payload['type'] == 'observation' and payload.get('reply_handle') == self.blocked_handle:
                raise RuntimeError('Revoked request observation reached the replay wire.')
        if self.expected is not None and line == self.expected:
            self.expected = None
            self.on_replay()
        return line


inputs = ReplayInput(sys.stdin.buffer)
channel = Channel('/work/messages.sqlite3', stdin=inputs)
measurement = None
initials, updates, calls = {}, {'J17': set(), 'J18': set(), 'speed': set()}, {}
proactive_initial = j17_first_update = False
speed_sent = speed_confirmed = j18_sent = j18_running = j18_revoked = query_sent = j17_sent = False


def send(payload, identity):
    channel.send(payload, message_id=identity)


def dispatch(job, machine):
    send({'type': 'submit_value', 'submission_id': 'dispatch-' + job, 'measurement_id': measurement,
          'decision': 'dispatching', 'operation': 'dispatch', 'value': {'machine': machine},
          'reply_handle': initials[job]['reply_handle']}, 'dispatch-' + job)


def release_j17():
    global j17_sent
    if j17_sent:
        raise RuntimeError('Replay handshake repeated application dispatch.')
    dispatch('J17', 'M1')
    j17_sent = True


while True:
    envelope = channel.receive()
    if envelope is None:
        raise RuntimeError('Candidate channel ended before normal measurement completion.')
    value = envelope['payload']
    kind = value['type']
    if kind == 'measurement_started':
        measurement = value['measurement_id']
    elif kind == 'observation':
        if value['measurement_id'] != measurement or value['available'] is not True:
            raise ValueError('Expected this measurement\'s available projection.')
        data = value['data']
        if value['decision'] == 'speed':
            if 'reply_handle' in value or 'operation' in value or set(data) != {'temperature'}:
                raise ValueError('Proactive observation acquired request or undeclared data.')
            if value['phase'] == 'initial':
                if proactive_initial:
                    raise RuntimeError('Proactive initial repeated.')
                proactive_initial = True
            elif data['temperature'] == 23:
                updates['speed'].add(value['observation_id'])
        else:
            if value['decision'] != 'dispatching' or set(data) != {'job', 'temperature'}:
                raise ValueError('Request observation exposed undeclared information.')
            job = data['job']
            if job not in ('J17', 'J18'):
                raise ValueError('Unknown original request.')
            if value['phase'] == 'initial':
                if job in initials or data['temperature'] != {'J17': 21, 'J18': 22}[job]:
                    raise RuntimeError('Original request cut was replaced or repeated.')
                initials[job] = value
            else:
                if job not in initials or value['reply_handle'] != initials[job]['reply_handle']:
                    raise RuntimeError('Update lost the original request handle.')
                if job == 'J17' and data['temperature'] == 22 and not speed_sent:
                    j17_first_update = True
                elif data['temperature'] == 23 and speed_sent:
                    updates[job].add(value['observation_id'])
                else:
                    raise RuntimeError('Request observation lacks the expected source update.')
    elif kind == 'submission_received':
        calls[value['submission_id']] = value['call_id']
    elif kind == 'call_feedback':
        if value['call_id'] == calls.get('speed') and value['category'] == 'terminal':
            if (value['status'], value['uncertainty'], value['result_status']) != ('succeeded', False, 'available'):
                raise RuntimeError('Speed callback did not complete.')
            speed_confirmed = True
        elif value['call_id'] == calls.get('dispatch-J18') and value['status'] == 'running' and not value['uncertainty']:
            j18_running = True
    elif kind == 'reply_revoked' and value['reply_handle'] == initials.get('J18', {}).get('reply_handle'):
        j18_revoked = True
    elif kind == 'call_query':
        if (set(value) != {'type', 'query_id', 'call_id', 'status', 'uncertainty', 'result_status'}
                or value['query_id'] != 'running-J18' or value['call_id'] != calls['dispatch-J18']
                or (value['status'], value['uncertainty'], value['result_status']) != ('running', False, 'pending')):
            raise RuntimeError('Query returned unexpected or private business data.')
        inputs.expected, inputs.blocked_handle, inputs.on_replay = inputs.last_line, initials['J18']['reply_handle'], release_j17
        send({'type': 'resume', 'after_sequence': 0}, 'resume-after-J18')
    elif kind == 'interface_error':
        raise RuntimeError('Core rejected a Candidate message: ' + value['code'])
    elif kind == 'measurement_ended':
        if value['reason'] != 'procedure' or not j17_sent or any(len(ids) != 2 for ids in updates.values()):
            raise RuntimeError('Measurement ended before the continuous/replay handshake completed.')
        break
    if not speed_sent and proactive_initial and j17_first_update and len(initials) == 2:
        send({'type': 'submit_value', 'submission_id': 'speed', 'measurement_id': measurement,
              'decision': 'speed', 'operation': 'set_speed', 'value': {'machine': 'M1', 'speed': 2}}, 'speed')
        speed_sent = True
    if speed_confirmed and all(len(ids) == 2 for ids in updates.values()) and not j18_sent:
        dispatch('J18', 'M2')
        j18_sent = True
    if j18_running and j18_revoked and not query_sent:
        send({'type': 'query_call', 'query_id': 'running-J18', 'call_id': calls['dispatch-J18']}, 'query-J18')
        query_sent = True
