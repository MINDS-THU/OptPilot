"""Fast real SDK/model/definition checks; no Docker or provider subprocesses."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_callback_adapter as callback_fixture
from _continuous_real_fixture import build_continuous_job_shop
from interactive_job_shop_fixture import FIXTURE, model_class
from test_continuous_observation_docker import CONTROLLER, confirm_owned_containers_absent
from optpilot._batch_support import validate_interaction_support
from optpilot.definition_resources import freeze_directory
from optpilot.sdk.candidate import Channel
from optpilot.sdk.candidate_protocol import encode_candidate_envelope


def continuous_model_class():
    namespace = {'__name__': 'continuous_fixture_model'}
    module = type(sys)('model')
    module.JobShopModel = model_class()
    source = FIXTURE / 'continuous-environment' / 'continuous_model.py'
    with patch.dict(sys.modules, {'model': module}):
        exec(compile(source.read_bytes(), str(source), 'exec'), namespace)
    return namespace['ContinuousJobShopModel']


def trace_inputs():
    def observation(scope, phase, identity, temperature):
        value = {'type': 'observation', 'measurement_id': 'measurement', 'decision': 'speed' if scope == 'speed' else 'dispatching',
                 'observation_id': identity, 'phase': phase, 'available': True, 'data': {'temperature': temperature}}
        if scope != 'speed':
            value.update(operation='dispatch', reply_handle='handle-' + scope)
            value['data']['job'] = scope
        return value
    def feedback(call, category, status, result):
        return {'type': 'call_feedback', 'measurement_id': 'measurement', 'call_id': call, 'category': category,
                'status': status, 'uncertainty': False, 'result_status': result}
    values = [
        {'type': 'program_started', 'program_run_id': 'candidate', 'role': 'candidate', 'options': None},
        {'type': 'measurement_started', 'measurement_id': 'measurement', 'decisions': ['dispatching', 'speed'], 'context': {'machines': ['M1', 'M2']}},
        observation('speed', 'initial', 'speed-join', None),
        observation('J17', 'initial', 'J17-initial', 21),
        observation('J18', 'initial', 'J18-initial', 22),
        observation('J17', 'update', 'J17-first-record', 22),
        {'type': 'submission_received', 'measurement_id': 'measurement', 'submission_id': 'speed', 'call_id': 'speed-call'},
        feedback('speed-call', 'terminal', 'succeeded', 'available'),
        observation('speed', 'update', 'speed-record-1', 23),
        observation('J17', 'update', 'J17-record-1', 23),
        observation('J18', 'update', 'J18-record-1', 23),
        observation('J18', 'update', 'J18-record-2', 23),
        observation('J17', 'update', 'J17-record-2', 23),
        observation('speed', 'update', 'speed-record-2', 23),
        {'type': 'submission_received', 'measurement_id': 'measurement', 'submission_id': 'dispatch-J18', 'call_id': 'J18-call'},
        feedback('J18-call', 'status', 'running', 'pending'),
        {'type': 'reply_revoked', 'measurement_id': 'measurement', 'reply_handle': 'handle-J18'},
        {'type': 'call_query', 'query_id': 'running-J18', 'call_id': 'J18-call', 'status': 'running', 'uncertainty': False, 'result_status': 'pending'},
        {'type': 'measurement_ended', 'measurement_id': 'measurement', 'reason': 'procedure'},
    ]
    return [{'message_id': 'core-' + str(index), 'sequence': index, 'payload': value} for index, value in enumerate(values, 1)]


class ContinuousFixtureTests(unittest.TestCase):
    def execute_candidate(self, envelopes, *, forbidden_replay=False):
        frames = [encode_candidate_envelope(item, direction='outbound') + b'\n' for item in envelopes]
        # The exact first late record traverses the wire twice, but application
        # progress still needs the second distinct record identity in all scopes.
        first_late = next(index for index, item in enumerate(envelopes) if item['payload'].get('observation_id') == 'speed-record-1')
        prefix = frames[:first_late + 1] + [frames[first_late]] + frames[first_late + 1:-1]
        replay = [frame for frame, item in zip(frames[:-1], envelopes[:-1])
                  if not (item['payload']['type'] == 'observation' and item['payload'].get('reply_handle') == 'handle-J18')]
        if forbidden_replay:
            replay.insert(0, frames[4])
        sent, channels = [], []
        class Input(io.BytesIO):
            index = 0
            def readline(self, limit):
                self.index += 1
                return super().readline(limit)
        incoming = Input(b''.join(prefix + replay + frames[-1:]))
        class Output(io.BytesIO):
            def write(self, value):
                sent.append((incoming.index, json.loads(bytes(value))))
                return super().write(value)
        outgoing = Output()
        with tempfile.TemporaryDirectory() as directory:
            class TestChannel(Channel):
                def __init__(self, path, *, stdin=None):
                    super().__init__(Path(directory) / 'messages.sqlite3', stdin=stdin, stdout=outgoing)
                    channels.append(self)
            module = type(sys)('candidate')
            module.Channel = TestChannel
            source = FIXTURE / 'continuous-candidate' / 'controller.py'
            with (patch.dict(sys.modules, {'candidate': module}), patch.dict(os.environ, {'OPTPILOT_CANDIDATE_SDK': '/explicit-test-sdk'}),
                  patch.object(sys, 'stdin', SimpleNamespace(buffer=incoming)), patch.object(sys, 'path', list(sys.path))):
                exec(compile(source.read_bytes(), str(source), 'exec'), {'__name__': '__main__'})
            unique_received = len(channels[0].received(limit=500))
        return sent, incoming.index, unique_received

    def test_real_sdk_requires_all_scopes_then_exact_replay_and_skips_duplicates(self):
        envelopes = trace_inputs()
        sent, reads, received = self.execute_candidate(envelopes)
        self.assertEqual([item['message_id'] for _, item in sent], ['speed', 'dispatch-J18', 'query-J18', 'resume-after-J18', 'dispatch-J17'])
        at = {item['message_id']: index for index, item in sent}
        self.assertEqual(at['speed'], 6)  # both initials, J17's first record and the proactive initial
        self.assertEqual(at['dispatch-J18'], 15)  # second record in every scope, plus exact duplicate wire frame
        self.assertEqual(at['query-J18'], 18)  # confirmed running and explicit reply_revoked
        self.assertEqual(at['resume-after-J18'], 19)
        self.assertEqual(at['dispatch-J17'], reads - 1)  # exact original query is the last replay frame
        self.assertEqual(received, len(envelopes))

    def test_candidate_detects_revoked_observation_even_before_sdk_duplicate_filter(self):
        with self.assertRaisesRegex(RuntimeError, 'Revoked request observation'):
            self.execute_candidate(trace_inputs(), forbidden_replay=True)

    def test_candidate_rejects_a_replaced_original_request_cut(self):
        envelopes = trace_inputs()
        envelopes[3]['payload']['data']['temperature'] = 22
        with self.assertRaisesRegex(RuntimeError, 'Original request cut'):
            self.execute_candidate(envelopes)

    def test_callback_two_equal_events_keep_distinct_ids_and_retry_reuses_native_effect(self):
        # Run the actual callback adapter and durable provider journal in-process.
        # The trusted acknowledgement helper is test-controlled; no Core/native
        # end-to-end delivery claim is made by this test.
        fixture = callback_fixture.CallbackAdapterTest()
        with patch.object(callback_fixture, 'model_class', return_value=continuous_model_class()):
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            fixture.advance('arrivals')
            originals = [item for item in fixture.poll()['messages'] if item['payload']['type'] == 'operation_requested']
            self.assertEqual([item['payload']['data']['job'] for item in originals], ['J17', 'J18'])
            response = fixture.submit('speed', 'set_speed', {'machine': 'M1', 'speed': 2})
            self.assertEqual(response['value']['status'], 'succeeded')
            late = [item for item in fixture.poll()['messages'] if item['payload'] == {'type': 'event', 'event': 'temperature', 'data': {'value': 23}}]
            self.assertEqual(len(late), 2)
            self.assertEqual(len({item['message_id'] for item in late}), 2)
            self.assertEqual(late[1]['sequence'], late[0]['sequence'] + 1)
            fixture.reopen()
            self.assertEqual(fixture.submit('speed', 'set_speed', {'machine': 'M1', 'speed': 2}), response)
            self.assertEqual([item for item in fixture.poll()['messages'] if item['payload'] == late[0]['payload']], late)
            with fixture.adapter.store.database() as db:
                state = json.loads(db.execute('SELECT state FROM models').fetchone()[0])
            self.assertEqual(state['speed_invocations'], 1)

    def test_fixture_freezes_supported_separate_definitions_and_safe_proactive_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / 'store'
            def binding(store):
                return {'adapter': {'source': freeze_directory(store, FIXTURE / 'candidate'), 'command': ['python3', 'controller.py'],
                                    'options_schema': {'type': 'null'}}, 'config': None, 'credentials': {}}
            fixture = build_continuous_job_shop(store, candidate_backend_binding=binding)
            result = validate_interaction_support(store, fixture['refs']['evaluation'], fixture['runtime'])
            self.assertTrue(result.valid, result.errors)
            decisions = fixture['documents']['task']['spec']['decisions']
            self.assertTrue(all(value['observe']['delivery'] == 'continuous' for value in decisions.values()))
            self.assertNotIn('request', decisions['speed']['observe']['sources'])
        namespace = {'__name__': 'speed_projection'}
        source = FIXTURE / 'continuous-functions' / 'observe_speed.py'
        exec(compile(source.read_bytes(), str(source), 'exec'), namespace)
        self.assertEqual(namespace['project']({'sources': {'temperature': {'available': False}}}), {'temperature': None})
        self.assertEqual(namespace['project']({'sources': {'temperature': {'available': True, 'value': {'payload': {'data': {'value': 23, 'private': 'hidden'}}}}}}), {'temperature': 23})

    def test_owned_container_cleanup_requires_confirmed_absence(self):
        class Journal:
            @contextmanager
            def database(self):
                yield SimpleNamespace(execute=lambda query: [('owned-submission',)])
            def read(self, submission):
                return {'container_id': 'owned-id', 'name': 'owned-name'}
        backend = SimpleNamespace(journal=Journal())
        commands = []
        def command(args):
            commands.append(args)
            return SimpleNamespace(returncode=1, stderr='Error: No such object: owned-id')
        backend._command = command
        self.assertEqual(confirm_owned_containers_absent([backend]), [{'submission_id': 'owned-submission', 'identities': ['owned-name', 'owned-id'], 'absent': True}])
        self.assertEqual(commands, [['container', 'inspect', 'owned-name'], ['container', 'inspect', 'owned-id']])
        backend._command = lambda args: SimpleNamespace(returncode=0, stderr='')
        with self.assertRaisesRegex(AssertionError, 'still exists'):
            confirm_owned_containers_absent([backend])
        backend._command = lambda args: SimpleNamespace(returncode=1, stderr='Cannot connect to Docker daemon')
        with self.assertRaisesRegex(AssertionError, 'not confirmed'):
            confirm_owned_containers_absent([backend])

    def test_native_crash_controller_compiles_without_executing(self):
        compile(CONTROLLER, '<continuous-controller>', 'exec')


if __name__ == '__main__':
    unittest.main()
