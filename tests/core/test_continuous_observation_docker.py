"""Opt-in native continuous callback, Candidate consumption and recovery tests.

Writing/importing this module does not start Docker. Only the explicitly gated
class does so. Fast fixture tests live in test_continuous_real_fixture.py.
"""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_interaction_evaluation_docker as baseline
from _continuous_real_fixture import build_continuous_job_shop
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_computations import read_computation
from optpilot._evaluation_projections import read_projection
from optpilot._evaluation_requests import _read_request
from optpilot._evaluation_records import _record_view
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend, candidate_replay_id
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


# This case runs twelve isolated observations alongside ordinary call, score and
# permission functions. Give the tested process and fixture room to finish under
# a busy local Docker engine while preserving finite failure deadlines.
EVALUATION_TIMEOUT_SECONDS = 1_200
CHECKPOINT_TIMEOUT_SECONDS = 900


CONTROLLER = r'''
import json,os,sys,time
from pathlib import Path
import optpilot._interaction_coordinator as coordinator_module
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._evaluation_projections import read_projection
from optpilot._evaluation_calls import read_call
from optpilot._evaluation_computations import read_computation
from optpilot._evaluation_program_messages import read_program_messages
from optpilot._evaluation_requests import _read_request
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend
root=Path(sys.argv[1]); mode=sys.argv[2]; saved=json.loads((root/'launch.json').read_text()); store=root/'store'
functions=DockerExecutionBackend(root/'functions',resource_store=store,image_id=saved['image'],timeout_seconds=20,max_output_bytes=65536)
candidates=CandidateDockerBackend(root/'candidates',resource_store=store,image_id=saved['image'],timeout_seconds=saved['evaluation_timeout_seconds'])
procedure=LocalProcedureBackend(root/'procedure',resource_store=store)
runner=InteractionEvaluationRunner(store,saved['evaluation'],saved['runtime'],state_dir=root/'controller',candidate_backend=candidates,
    procedure_backend=procedure,function_backend=functions,initialization_schema=saved['initialization_schema'],run_id=saved['run_id'])
def crash(extra,code):
    with database(store) as db:
        executions=[dict(row) for row in db.execute('SELECT execution_id,submission_id,backend_execution_id FROM evaluation_executions WHERE backend_id=?',(candidates.backend_id,))]
        calls=[row[0] for row in db.execute('SELECT call_id FROM evaluation_calls')]
    call_keys=('call_id','submission_id','adapter_journal_id')
    originals=[{key: call[key] for key in call_keys} for call in (read_call(store, identity) for identity in calls)]
    state={'mode':mode,'execution':executions[0],'calls':originals,**extra}
    with open(root/('continuous-'+mode+'-crash.json'),'w') as stream:
        json.dump(state,stream);stream.flush();os.fsync(stream.fileno())
    os._exit(code)
if mode=='projection':
    original_finish=coordinator_module.finish_projection
    def finish(store_arg,computation_id,**kwargs):
        projection=read_projection(store_arg,computation_id)
        cause=projection['cause']; source=projection['source']['input']['sources'].get('temperature',{})
        if (cause['kind']=='observation' and cause['decision']=='dispatching' and cause['trigger']['kind']=='record'
                and source.get('available') and source['value']['payload']['data']['value']==23):
            computation=read_computation(store_arg,computation_id)
            if computation['finished_at'] is None or projection['delivery'] is not None or len(computation['attempts'])!=1:
                raise RuntimeError('Expected a real completed projection attempt before delivery.')
            crash({'projection':projection,'computation':computation},92)
        return original_finish(store_arg,computation_id,**kwargs)
    coordinator_module.finish_projection=finish
elif mode=='replay':
    gateway=runner.coordinator.candidate_services
    original_ack=gateway.ack_replay
    def ack(journal_id,sequence,*,delivery_receipt=None):
        if delivery_receipt is not None and delivery_receipt['phase']=='sent':
            saved=gateway.read(journal_id)
            with database(store) as db:
                actor=_read_request(db,journal_id)['actor_run_id']
            messages=read_program_messages(store,actor,direction='outbound',limit=1000)
            message=next(item for item in messages if item['sequence']==sequence)
            if message['envelope']['payload'].get('query_id')=='running-J18':
                crash({'journal_id':journal_id,'receipt':delivery_receipt,'envelope':message['envelope'],'service':saved},93)
        return original_ack(journal_id,sequence,delivery_receipt=delivery_receipt)
    gateway.ack_replay=ack
else:
    raise ValueError('Unknown intentional crash checkpoint.')
deadline=time.monotonic()+saved['checkpoint_timeout_seconds']
while time.monotonic()<deadline:
    result=runner.step()
    if result['run']['sealed_at'] is not None:
        raise RuntimeError('Evaluation completed without the requested crash checkpoint.')
raise RuntimeError('Continuous fixture did not reach its durable crash checkpoint.')
'''


def confirm_owned_containers_absent(backends):
    """Confirm each provider-journaled name/ID is absent; daemon errors fail.

    Baseline cleanup validates provider ownership before removal. This second
    check never removes a container and cannot silently treat inspect failures
    such as a stopped Docker daemon as successful cleanup.
    """
    proof = []
    for backend in backends:
        if backend is None:
            continue
        with backend.journal.database() as db:
            submissions = [row[0] for row in db.execute('SELECT submission FROM jobs')]
        for submission in submissions:
            job = backend.journal.read(submission)
            # Check both the deterministic name and recorded ID: an absent
            # stale ID must not hide a container left at the original name.
            identities = list(dict.fromkeys(value for value in (job['name'], job['container_id']) if value))
            for identity in identities:
                result = backend._command(['container', 'inspect', identity])
                stderr = result.stderr.decode('utf-8', 'replace') if isinstance(result.stderr, bytes) else result.stderr
                if result.returncode == 0:
                    raise AssertionError('Owned test container still exists after cleanup: ' + identity)
                if 'No such object:' not in stderr and 'No such container:' not in stderr:
                    raise AssertionError('Container absence was not confirmed: ' + identity + ': ' + stderr)
            proof.append({'submission_id': submission, 'identities': identities, 'absent': True})
    return proof


@unittest.skipUnless(os.name == 'posix' and os.environ.get('OPTPILOT_TEST_DOCKER') == '1',
                     'POSIX and OPTPILOT_TEST_DOCKER=1 required for actual continuous Evaluation')
class ContinuousObservationDockerTests(unittest.TestCase):
    open = baseline.InteractionEvaluationDockerTests.open

    def providers(self):
        return (
            DockerExecutionBackend(self.root / "functions", resource_store=self.store, image_id=self.image,
                                   timeout_seconds=20, max_output_bytes=65536),
            CandidateDockerBackend(self.root / "candidates", resource_store=self.store, image_id=self.image,
                                   timeout_seconds=EVALUATION_TIMEOUT_SECONDS),
            LocalProcedureBackend(self.root / "procedure", resource_store=self.store),
        )

    def finish(self):
        deadline = time.monotonic() + EVALUATION_TIMEOUT_SECONDS
        result = None
        while time.monotonic() < deadline:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                return result
            time.sleep(.03)
        blockers = result["blockers"] if result is not None else []
        self.fail(f"Continuous Evaluation did not seal: {blockers!r} workspace={self.root}")

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='optpilot-continuous-e2e-'))
        self.store, self.runner = self.root / 'store', None
        self.image = os.environ.get('OPTPILOT_TEST_DOCKER_IMAGE', baseline.IMAGE)
        self.addCleanup(self.cleanup)
        self.functions, self.candidates, self.procedure = self.providers()
        self.fixture = build_continuous_job_shop(self.store, candidate_backend_binding=self.candidates.binding)
        self.launch = {'evaluation': self.fixture['refs']['evaluation'], 'runtime': self.fixture['runtime'],
            'initialization_schema': self.fixture['initialization_schema'], 'run_id': 'real-continuous-evaluation', 'image': self.image,
            'evaluation_timeout_seconds': EVALUATION_TIMEOUT_SECONDS, 'checkpoint_timeout_seconds': CHECKPOINT_TIMEOUT_SECONDS}
        (self.root / 'launch.json').write_text(json.dumps(self.launch))

    def cleanup(self):
        keep = os.environ.get('OPTPILOT_KEEP_INTERACTION_TESTS') == '1'
        # Reuse baseline process shutdown and ownership-validated rm, but keep
        # journals until absence has been independently confirmed for every job.
        with patch.dict(os.environ, {'OPTPILOT_KEEP_INTERACTION_TESTS': '1'}):
            baseline.InteractionEvaluationDockerTests.cleanup(self)
        proof = confirm_owned_containers_absent((getattr(self, 'functions', None), getattr(self, 'candidates', None)))
        (self.root / 'cleanup-proof.json').write_text(json.dumps(proof, indent=2))
        self.cleanup_proof = proof
        if not keep:
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)

    def assert_results(self, result):
        self.assertIsNotNone(result['run']['sealed_at'])
        self.assertEqual(result['blockers'], [])
        with database(self.store) as db:
            records = {row['record_id']: {**_record_view(db, row), 'envelope': read_json(db, row['envelope_blob'])}
                       for row in db.execute('SELECT * FROM evaluation_message_records')}
            computations = [row[0] for row in db.execute("SELECT computation_id FROM evaluation_computations WHERE purpose='decision_observe'")]
            messages = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='outbound' ORDER BY sequence")]
            outputs = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='inbound' ORDER BY sequence")]
            requests = {row['request_id']: dict(row) for row in db.execute('SELECT * FROM evaluation_system_requests')}
            calls = [dict(row) for row in db.execute('SELECT * FROM evaluation_calls')]
            executions = [dict(row) for row in db.execute('SELECT * FROM evaluation_executions WHERE backend_id=?', (self.candidates.backend_id,))]
            services = [_read_request(db, row[0]) for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='candidate_service'")]
            scores = [json.loads(row[0]) for row in db.execute('SELECT result_json FROM evaluation_scores')]
        projections = [read_projection(self.store, identity) for identity in computations]
        self.assertEqual([item['message_id'] for item in outputs], ['speed', 'dispatch-J18', 'query-J18', 'resume-after-J18', 'dispatch-J17'])
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(executions), 1)
        self.assertEqual([item['value'] for item in scores], [{'makespan': 4, 'completed': 2}])
        late = {identity: record for identity, record in records.items()
                if record['envelope']['payload'] == {'type': 'event', 'event': 'temperature', 'data': {'value': 23}}}
        self.assertEqual(len(late), 2)
        self.assertEqual(len({item['envelope']['message_id'] for item in late.values()}), 2)
        observed = [item for item in messages if item['payload']['type'] == 'observation']
        for job, temperature in (('J17', 21), ('J18', 22)):
            matching = [item for item in projections if item['cause']['decision'] == 'dispatching'
                        and item['delivery']['envelope']['payload']['data']['job'] == job]
            self.assertEqual(len(matching), 4 if job == 'J17' else 3)
            initial = next(item for item in matching if item['cause']['trigger']['kind'] == 'request')
            original_record = records[requests['dispatch:' + job]['original_record_id']]
            self.assertEqual(initial['cause']['read_at'], {key: original_record[key] for key in ('position', 'wall_time', 'system_time')})
            self.assertEqual(initial['delivery']['envelope']['payload']['data'], {'job': job, 'temperature': temperature})
            self.assertFalse(any(item['cause']['trigger']['kind'] == 'catchup' for item in matching))
            if job == 'J17':
                source = next(record for record in records.values() if
                              record['payload'] == {'type': 'event', 'event': 'temperature', 'data': {'value': 22}})
                first_update = next(item for item in matching if item['cause']['trigger'].get('record_id') == source['record_id'])
                self.assertEqual(first_update['cause']['read_at'], {key: source[key] for key in ('position', 'wall_time', 'system_time')})
                self.assertEqual(first_update['delivery']['envelope']['payload']['data'], {'job': job, 'temperature': 22})
            self.assertEqual({item['source']['input']['sources']['request']['value']['job'] for item in matching}, {job})
            self.assertEqual({item['cause']['trigger']['original_record_id'] for item in matching}, {original_record['record_id']})
            self.assertEqual(len({item['cause']['trigger']['reply_handle'] for item in matching}), 1)
        later = [item for item in projections if item['cause']['trigger'].get('record_id') in late]
        self.assertEqual(len(later), 6)
        self.assertEqual(len({item['cause']['notice']['observation_id'] for item in later}), 6)
        for item in later:
            record = late[item['cause']['trigger']['record_id']]
            self.assertEqual(item['cause']['read_at'], {key: record[key] for key in ('position', 'wall_time', 'system_time')})
            self.assertEqual(item['delivery']['envelope']['payload']['phase'], 'update')
            self.assertEqual(item['delivery']['envelope']['payload']['data']['temperature'], 23)
        proactive = [item for item in observed if item['payload']['decision'] == 'speed']
        self.assertEqual(sum(item['payload']['phase'] == 'initial' for item in proactive), 1)
        self.assertTrue(all('reply_handle' not in item['payload'] and 'operation' not in item['payload'] for item in proactive))
        replay = next(item for item in services if item['method'] == 'resume')
        self.assertEqual({item['method'] for item in services}, {'query_call', 'resume'})
        progress = replay['progress']['candidate_service']['resume']
        self.assertEqual(progress['cursor'], progress['upper_sequence'])
        originals = {item['sequence']: item for item in messages}
        j18_ids = {item['message_id'] for item in observed if item['payload'].get('data', {}).get('job') == 'J18'}
        self.assertEqual(len(j18_ids), 3)
        self.assertEqual({item['phase'] for item in progress['receipts'] if item['message_id'] in j18_ids}, {'filtered'})
        with self.candidates.channel.database() as db:
            provider = {row['replay_id']: dict(row) for row in db.execute('SELECT * FROM replays WHERE submission=?', (executions[0]['submission_id'],))}
        self.assertFalse(j18_ids & {item['message_id'] for item in provider.values()})
        for receipt in progress['receipts']:
            self.assertEqual(receipt['message_id'], originals[receipt['sequence']]['message_id'])
            if receipt['phase'] == 'sent':
                row = provider[candidate_replay_id(replay['journal_id'], receipt['message_id'])]
                self.assertEqual(json.loads(row['frame']), originals[receipt['sequence']])
                self.assertEqual(json.loads(row['receipt'])['phase'], 'sent')
        encoded = json.dumps(messages)
        for secret in ('hidden-J17', 'hidden-J18', '"private"', '"duration"'):
            self.assertNotIn(secret, encoded)
        with sqlite3.connect(self.root / 'controller' / 'adapter' / 'provider' / 'callback.sqlite3') as db:
            states = [json.loads(row[0]) for row in db.execute('SELECT state FROM models')]
            self.assertEqual(len(states), 1)
            self.assertEqual(states[0]['speed_invocations'], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM calls').fetchone()[0], 3)
        return {'execution': executions[0], 'calls': calls, 'projections': projections, 'replay': replay,
                'provider_replays': provider, 'messages': messages}

    def test_actual_continuous_updates_original_cuts_and_filtered_resume_complete(self):
        self.open()
        self.assert_results(self.finish())

    def checkpoint(self, mode, expected_code):
        path = self.root / f'continuous-{mode}-crash.json'
        lock_deadline = time.monotonic() + 10
        while True:
            child = subprocess.Popen(
                [sys.executable, '-c', CONTROLLER, str(self.root), mode],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                output, errors = child.communicate(timeout=CHECKPOINT_TIMEOUT_SECONDS + 30)
            except BaseException:
                child.kill()
                child.wait(timeout=10)
                raise
            if (child.returncode == 1 and not path.exists()
                    and b'An original callback Adapter host still owns this provider directory.' in errors
                    and time.monotonic() < lock_deadline):
                time.sleep(.03)
                continue
            self.assertEqual(child.returncode, expected_code, (output, errors, str(self.root), mode))
            return json.loads(path.read_text())

    def test_controller_losses_retry_the_same_projection_and_replay(self):
        before_delivery = self.checkpoint('projection', 92)
        before_replay_ack = self.checkpoint('replay', 93)

        self.functions, self.candidates, self.procedure = self.providers()
        deadline = time.monotonic() + 10
        while True:
            try:
                self.open()
                break
            except ValueError as error:
                if not isinstance(error.__cause__, BlockingIOError) or time.monotonic() >= deadline:
                    raise
                time.sleep(.03)
        facts = self.assert_results(self.finish())

        current_calls = {item['call_id']: read_call(self.store, item['call_id']) for item in facts['calls']}
        for crash in (before_delivery, before_replay_ack):
            for key, value in crash['execution'].items():
                self.assertEqual(facts['execution'][key], value)
            for original_call in crash['calls']:
                self.assertEqual({key: current_calls[original_call['call_id']][key] for key in original_call},
                                 original_call)

        original = before_delivery['computation']
        current = read_computation(self.store, original['computation_id'])
        self.assertEqual(current['attempts'], original['attempts'])
        self.assertEqual(current['input'], original['input'])
        projection = next(item for item in facts['projections'] if item['computation_id'] == original['computation_id'])
        self.assertEqual(projection['cause'], before_delivery['projection']['cause'])
        self.assertIsNotNone(projection['delivery'])
        self.assertEqual(sum(item['message_id'] == projection['cause']['delivery_id'] for item in facts['messages']), 1)

        receipt = before_replay_ack['receipt']
        replay_id = receipt['replay_id']
        self.assertEqual(facts['replay']['journal_id'], before_replay_ack['journal_id'])
        self.assertEqual(json.loads(facts['provider_replays'][replay_id]['frame']), before_replay_ack['envelope'])
        self.assertEqual(json.loads(facts['provider_replays'][replay_id]['receipt']), receipt)
        receipts = facts['replay']['progress']['candidate_service']['resume']['receipts']
        self.assertEqual(sum(item['replay_id'] == replay_id and item['phase'] == 'sent' for item in receipts), 1)


if __name__ == '__main__':
    unittest.main()
