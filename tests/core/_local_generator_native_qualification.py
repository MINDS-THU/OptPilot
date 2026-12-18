"""Opt-in bounded qualification through the real local Generator controller.

This module is not an automatic TestCase and has no unconditional cleanup.
Only its frozen launcher may call qualify. Offline tests may author definitions
and inspect plans, but must not invoke native providers.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import time
from unittest.mock import patch
from uuid import uuid4

from _callback_close_observer import observe_close
from _simcraft_shared_native_guard import (
    DockerAuthority, TERMINAL, clean_submission, require, verify_final_inventory, write_json,
)
from interactive_job_shop_fixture import INITIALIZATION_SCHEMA
from test_interaction_generator_docker import build_generator_evaluation
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import read_database
from optpilot._local_generator import resolve_generator
from optpilot.callback_adapter_runtime import CallbackAdapterHost
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.evaluation_ledger import read_evaluation
from optpilot.local_evaluation import (
    _controller_lock, _deployment_providers, inspect_local_deployment, local_evaluation_status,
    prepare_local_evaluation, request_local_evaluation_cancel, resume_local_evaluation,
)

QUALIFICATION_SECONDS = 850
SUPERVISOR_SECONDS = 900
MAX_SUBMISSIONS = 200
MAX_GENERATOR_SUBMISSIONS = 3
GENERATOR_SECONDS = 600
FUNCTION_SECONDS = 30

CANCEL_PROCEDURE = '''import json, sys, time
start = json.loads(sys.stdin.readline())
counter = 0

def service(method, **params):
    global counter
    counter += 1
    identity = 'cancel-procedure-' + str(counter)
    print(json.dumps({'id': identity, 'method': method, 'params': params}), flush=True)
    while True:
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError('Original Procedure channel ended')
        reply = json.loads(line)
        if reply['id'] == identity and reply['outcome'] != 'unconfirmed':
            if reply['outcome'] != 'ok':
                raise RuntimeError(str(reply))
            return reply['value']

service('open_system', environment='factory', initial=start['options']['initial'], events=[])
actor = service('start_generator', participant='search')
while True:
    service('get_program', run_id=actor)
    time.sleep(.25)
'''


def plan():
    return {'qualification_seconds': QUALIFICATION_SECONDS, 'supervisor_seconds': SUPERVISOR_SECONDS,
            'cleanup_initial_wait_seconds': 300, 'cleanup_pending_seconds': 30,
            'max_observed_submissions': MAX_SUBMISSIONS,
            'max_observed_generator_submissions': MAX_GENERATOR_SUBMISSIONS,
            'submission_limit_is_hard': False, 'minimum_start_disk_GiB': 8, 'minimum_running_disk_GiB': 5,
            'modes': ['success', 'cancel'], 'controller': 'inspect -> prepare twice -> resume',
            'success': ['two Generators plus value Candidate', 'trial_count quota and exact retry',
                        'trial feedback, finish and independent final score', 'sealed resume is idempotent'],
            'cancel': ['pause after original Generator running and start receipt', 'same provider and execution recovery',
                       'durable local cancellation', 'confirmed Procedure and Generator termination'],
            'cleanup': 'original controller and submission locks, pinned authority, terminal full IDs only',
            'callback': 'new close observer; operator_close required after sealed runs',
            'native_started': False}


def author(root, mode, image, docker):
    require(mode in ('success', 'cancel'), 'Unknown qualification mode.')
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    store, state = root / 'store', root / 'local'
    backend = CandidateDockerBackend(root / 'generator', resource_store=store, image_id=image,
        docker_command=docker, timeout_seconds=GENERATOR_SECONDS, native_engine_reads=True)
    evaluation, runtime, training, final = build_generator_evaluation(store, backend.binding)
    if mode == 'cancel':
        source = root / 'cancel-procedure'
        source.mkdir()
        (source / 'procedure.py').write_text(CANCEL_PROCEDURE)
        definition = deepcopy(read_definition(store, evaluation)['document'])
        definition['spec']['procedure']['source'] = freeze_directory(store, source)
        evaluation = register_definition(store, definition, artifact_id='local-generator-cancel')['ref']
    deployment = {'initializationSchema': INITIALIZATION_SCHEMA,
        'functions': {'imageId': image, 'dockerCommand': docker, 'timeoutSeconds': FUNCTION_SECONDS,
                      'maxOutputBytes': 65536, 'nativeEngineReads': True},
        'generator': {'imageId': image, 'dockerCommand': docker, 'timeoutSeconds': GENERATOR_SECONDS,
                      'maxLineBytes': 1048576, 'maxStderrBytes': 65536, 'maxMessages': 100000,
                      'maxJournalBytes': 67108864, 'nativeEngineReads': True}}
    return {'root': root, 'store': store, 'state': state, 'run_id': 'local-generator-' + mode,
            'mode': mode, 'evaluation_ref': evaluation, 'runtime': runtime, 'deployment': deployment,
            'training': training, 'final': final}


def arguments(case):
    return {key: case[key] for key in ('evaluation_ref', 'runtime', 'deployment')} | {
        'state_dir': case['state'], 'profile': 'interaction', 'environment': 'factory'}


def identity_snapshot(case):
    with read_database(case['store']) as db:
        return {'runs': [dict(row) for row in db.execute('SELECT id,evaluation_version,runtime_json,procedure_run_id FROM evaluation_runs')],
                'actors': [dict(row) for row in db.execute('SELECT run_id,role,participant,definition_version FROM evaluation_actors ORDER BY run_id')],
                'executions': [dict(row) for row in db.execute('''SELECT execution_id,backend_id,submission_id,backend_execution_id,
                    request_digest FROM evaluation_executions ORDER BY execution_id''')]}


def generator_identities(case):
    with read_database(case['store']) as db:
        return [dict(row) for row in db.execute('''SELECT e.execution_id,e.backend_id,e.submission_id,e.backend_execution_id,
            e.request_digest FROM evaluation_executions e WHERE backend_id=? ORDER BY execution_id''',
            (case['providers']['generator'].backend_id,))]


def prepare_case(case):
    review = inspect_local_deployment(case['store'], **arguments(case))
    write_json(case['root'] / 'deployment-review.json', review)
    require(review['ready'], 'Original local deployment review failed.')
    with read_database(case['store']) as db:
        require(db.execute('SELECT COUNT(*) FROM evaluation_runs').fetchone()[0] == 0,
                'Review allocated an Evaluation run.')
    prepared = prepare_local_evaluation(case['store'], **arguments(case), run_id=case['run_id'],
                                      expected_deployment_id=review['deployment_id'])
    original = identity_snapshot(case)
    require(not original['executions'], 'Prepare admitted native execution.')
    prepare_local_evaluation(case['store'], **arguments(case), run_id=case['run_id'],
                             expected_deployment_id=review['deployment_id'])
    require(identity_snapshot(case) == original, 'Exact preparation retry changed identities.')
    bindings, (candidate, functions, procedure), _ = _deployment_providers(case['store'], case['state'],
        case['evaluation_ref'], case['runtime'], 'interaction', 'factory', case['deployment'])
    require(candidate is None, 'Generator path unexpectedly selected a Candidate provider.')
    generator = resolve_generator(case['store'], case['runtime'], case['deployment'], expected=bindings)
    case['providers'] = {'generator': generator, 'functions': functions, 'procedure': procedure}
    case['authorities'] = {kind: DockerAuthority(provider) for kind, provider in case['providers'].items()
                           if kind != 'procedure'}
    write_json(case['root'] / 'native-authorities.json',
               {kind: authority.expected for kind, authority in case['authorities'].items()})
    write_json(case['root'] / 'prepared.json', {'status': prepared, 'identities': original})


def write_once_json(path, value):
    """Publish one immutable attempt record; existing evidence is never replaced."""
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def new_attempt(case, phase):
    require(phase in ('initial', 'pause', 'cancel-resume', 'recovery', 'recovery-cleanup', 'lifecycle-audit'),
            'Unknown qualification attempt phase.')
    parent = case['root'] / 'attempts'
    parent.mkdir(mode=0o700, exist_ok=True)
    require(not parent.is_symlink(), 'Attempt evidence requires an ordinary directory.')
    attempt = parent / (phase + '-' + uuid4().hex)
    attempt.mkdir(mode=0o700, exist_ok=False)
    write_once_json(attempt / 'attempt.json', {'attempt_id': attempt.name, 'phase': phase,
        'run_id': case['run_id'], 'started_at': time.time(), 'started_monotonic_ns': time.monotonic_ns()})
    return attempt


@contextmanager
def close_observations(case, stage, attempt):
    """Observe each close in its own immutable attempt/snapshot namespace."""
    original = CallbackAdapterHost.close
    records = []

    def close(host):
        resolution = getattr(host, 'resolution', None)
        configuration = resolution.get('configuration') if isinstance(resolution, dict) else None
        if not isinstance(configuration, dict) or configuration.get('run_id') != case['run_id']:
            return original(host)
        directory = attempt / ('callback-close-' + str(len(records)))
        holder, snapshots = {}, []
        created = False
        next_snapshot = 0

        def persist(receipt):
            nonlocal created, next_snapshot
            if not created:
                directory.mkdir(mode=0o700, exist_ok=False)
                created = True
            path = directory / ('observation-' + str(next_snapshot) + '.json')
            next_snapshot += 1
            write_once_json(path, receipt)
            snapshots.append(str(path))
            holder.clear()
            holder.update(receipt)

        try:
            value = observe_close(host, original, run_id=case['run_id'], persist=persist)
        except BaseException:
            records.append({'directory': str(directory), 'snapshots': snapshots,
                            'normal_return': False, 'receipt': holder})
            raise
        records.append({'directory': str(directory), 'snapshots': snapshots,
                        'normal_return': True, 'receipt': holder})
        return value

    with patch.object(CallbackAdapterHost, 'close', close):
        yield records
    require(len(records) == 1, 'Expected exactly one original Callback close observation.')
    for item in records:
        receipt = item['receipt']
        require(item['normal_return'] and receipt.get('close_returned') is True,
                'Original Callback close did not return normally.')
        require(receipt.get('after', {}).get('returncode') is not None, 'Original Callback host has not exited.')
        if stage == 'sealed':
            require(receipt.get('classification') == 'operator_close', 'Sealed Callback close is unconfirmed.')


def drive(case, cancel_path, deadline, *, pause=False, cleanup=False, phase=None):
    attempt = new_attempt(case, phase or ('recovery' if cleanup else 'pause' if pause else 'initial'))
    milestone, receipts, status = [], [], None
    requested = False
    try:
        if cleanup:
            current = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
            if current['evaluation']['sealed_at'] is not None:
                write_once_json(attempt / 'cleanup-reentry.json', {
                    'status': current, 'controller_started': False, 'callback_close_expected': False,
                    'reason': 'Original Evaluation already sealed; proceed to independent terminal cleanup audit.'})
                return current, []

        def stop_controller():
            nonlocal requested
            if not cleanup and ((cancel_path is not None and cancel_path.exists()) or time.monotonic() >= deadline):
                if not requested:
                    request_local_evaluation_cancel(state_dir=case['state'], run_id=case['run_id'])
                    requested = True
            if pause and not requested:
                current = generator_identities(case)
                if current and generator_running(case, current):
                    milestone.extend(current)
                    return True
            return False

        with close_observations(case, 'paused' if pause else 'sealed', attempt) as receipts:
            status = resume_local_evaluation(state_dir=case['state'], run_id=case['run_id'],
                                             cancel_event=stop_controller, poll_seconds=.05)
        write_once_json(attempt / ('paused.json' if pause else 'completed.json'),
                        {'status': status, 'generator_identities': milestone, 'close_receipts': receipts,
                         'qualification_cancel_requested': requested})
        if requested:
            raise RuntimeError('Qualification budget or cancellation marker requested cleanup.')
        if pause:
            require(milestone and status['evaluation']['sealed_at'] is None, 'Run ended before in-flight recovery milestone.')
        else:
            require(status['evaluation']['sealed_at'] is not None, 'Original local Evaluation is not sealed.')
        return status, milestone
    except BaseException as error:
        write_once_json(attempt / 'failed.json', {'error': f'{type(error).__name__}: {error}',
            'status': status, 'generator_identities': milestone, 'close_receipts': receipts,
            'qualification_cancel_requested': requested})
        raise



def generator_running(case, identities):
    """Require original running guardian and receipt before pausing recovery."""
    backend = case['providers']['generator']
    with read_database(case['store']) as core:
        for identity in identities:
            if not identity['backend_execution_id']:
                return False
            with backend.journal.lock(identity['submission_id']):
                job = backend.journal.read(identity['submission_id'])
                state = json.loads(core.execute('SELECT state_json FROM evaluation_executions WHERE execution_id=?',
                                               (identity['execution_id'],)).fetchone()[0])
                if (job is None or state != job['status'] or state['status'] != 'running'
                        or state['uncertainty'] is not False or job['container_id'] != identity['backend_execution_id']
                        or state['native']['guardian']['status'] != 'running'
                        or state['native']['guardian']['started_at'] is None):
                    return False
                with backend.journal.database() as db:
                    starts = list(db.execute("SELECT value FROM evidence WHERE submission=? AND kind='start_receipt'",
                                             (identity['submission_id'],)))
                if len(starts) != 1 or json.loads(starts[0][0]) != {'returncode': 0}:
                    return False
    return True


def audit_lifecycle(case, cleanup):
    from _local_generator_native_audit import audit_case
    attempt = new_attempt(case, 'lifecycle-audit')
    def persist(name, value):
        require(Path(name).name == name, 'Audit evidence path must be one ordinary filename.')
        write_once_json(attempt / name, value)
    try:
        with _controller_lock(case['state']):
            result = audit_case(case, cleanup, persist)
        persist('report.json', result)
        require(result['status'] == 'passed', 'Original native lifecycle audit failed: ' + str(result['errors']))
        return {'attempt': str(attempt), **result}
    except BaseException as error:
        persist('failed.json', {'error': f'{type(error).__name__}: {error}'})
        raise


def verify_success(case):
    status = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
    require(status['procedure'] == {'status': 'succeeded', 'uncertainty': False}, 'Original Procedure did not succeed.')
    with read_database(case['store']) as db:
        actors = {row['participant']: dict(row) for row in db.execute("SELECT * FROM evaluation_actors WHERE role='generator'")}
        trials = {row['submission_id']: dict(row) for row in db.execute('SELECT * FROM evaluation_trial_submissions')}
        measurements = {row['purpose']: dict(row) for row in db.execute('SELECT * FROM evaluation_measurements')}
        requests = {(row['scope_id'], row['request_id']): json.loads(row['terminal_json']) for row in db.execute(
            "SELECT * FROM evaluation_requests WHERE channel='service' AND terminal_json IS NOT NULL")}
        scores = [json.loads(row[0]) for row in db.execute('SELECT result_json FROM evaluation_scores')]
        selected = [dict(row) for row in db.execute('SELECT * FROM evaluation_candidate_selections')]
        feedback = {row['submission_id']: (dict(row), read_json(db, row['feedback_input_blob'])) for row in db.execute(
            '''SELECT c.*, a.feedback_succeeded FROM evaluation_trial_completions c
               JOIN evaluation_trial_feedback_attempts a USING(submission_id)''')}
        report = read_evaluation(case['store'], case['run_id'])
        from optpilot._evaluation_results import _report
        frozen_report = _report(db, case['run_id'], report['report_revision'])
        require(db.execute('SELECT COUNT(*) FROM evaluation_measurements').fetchone()[0] == 2, 'Extra measurements appeared.')
    require(set(actors) == {'search', 'control'} and set(trials) == {'slow', 'fast'}, 'Generator/trial identities differ.')
    require(all(json.loads(actor['state_json'])['status'] == 'succeeded' for actor in actors.values()), 'Generator did not succeed.')
    candidate, = json.loads(actors['search']['finished_candidates_json'])
    require(json.loads(actors['control']['finished_candidates_json']) == [] and len(selected) == 1
            and selected[0]['candidate_version'] == candidate, 'Original finish/selection differs.')
    search, control = actors['search']['run_id'], actors['control']['run_id']
    require(requests[search, 'over-quota']['error']['code'] == 'budget_exhausted', 'Trial quota was not enforced.')
    require(requests[search, 'slow-initial']['value']['status'] == 'accepted'
            and requests[search, 'slow-distinct-sdk-id']['value']['submission_id'] == 'slow', 'Exact trial retry changed identity.')
    require(all(requests[control, key]['outcome'] == 'rejected' for key in ('cross-read', 'cross-poll', 'cross-id')),
            'Generator crossed trial ownership.')
    require(set(measurements) == {'trial', 'final'} and measurements['trial']['task_instance_version'] == case['training']
            and measurements['final']['task_instance_version'] == case['final']
            and measurements['trial']['candidate_run_id'] != measurements['final']['candidate_run_id'],
            'Final assessment reused the trial measurement/actor.')
    require([score['value'] for score in scores] == [1.25, 1.25], 'Original trial/final score differs.')
    require(json.loads(trials['fast']['current_result_json'])['feedback'] == {'train_speed': 1.25}
            and json.loads(trials['slow']['current_result_json'])['error'] == 'Trial feedback could not be produced.'
            and {key: row['feedback_succeeded'] for key, (row, _) in feedback.items()} == {'fast': 1, 'slow': 0},
            'Original feedback success/failure differs.')
    row, = frozen_report['rows']
    require(row['participant'] == 'search' and row['status'] == 'complete'
            and row['measurement_ids'] == [measurements['final']['measurement_id']], 'Final report differs.')
    require(len(generator_identities(case)) == 2, 'Generator execution identities duplicated.')
    return {'actors': actors, 'trials': trials, 'measurements': measurements, 'scores': scores,
            'feedback': feedback, 'selection': selected, 'report': frozen_report}


def cleanup_case(case, *, require_success):
    """Keep the original controller lock through terminal audit and exact removal."""
    with _controller_lock(case['state']):
        return _cleanup_case_locked(case, require_success=require_success)



def retained_removals(previous):
    """Keep complete first-removal evidence across any number of cleanup retries."""
    removed = {}
    for item in [*previous.get('previous_removals', []), *previous.get('containers', [])]:
        if item.get('confirmed_absent') is True:
            key = (item['backend_id'], item['submission_id'])
            if key not in removed or ('removal' not in removed[key] and 'removal' in item):
                removed[key] = item
    return removed


def _cleanup_case_locked(case, *, require_success):
    """Remove only fully settled exact IDs under original per-submission locks."""
    receipt = {'confirmed': False, 'errors': [], 'procedures': [], 'containers': [], 'inventories': []}
    path = case['root'] / 'native-cleanup.json'
    previous = json.loads(path.read_text()) if path.exists() else {}
    removed = retained_removals(previous)
    receipt['previous_removals'] = list(removed.values())
    def save():
        write_json(path, receipt)
    try:
        status = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
        require(status['evaluation']['sealed_at'] is not None,
                'Original controller/Evaluation remains active; containers retained.')
        procedure = case['providers']['procedure']
        with procedure.store.database() as db:
            jobs = [dict(row) for row in db.execute('SELECT submission,native_id FROM runs')]
        for job in jobs:
            state = procedure.inspect(job['submission'], job['native_id'])
            receipt['procedures'].append({**job, 'state': state})
            save()
            require(state['status'] in ({'succeeded'} if require_success else TERMINAL)
                    and state['uncertainty'] is False and not state['native']['broker_alive'],
                    'Original Procedure/broker termination unconfirmed; containers retained.')
        scopes = []
        for kind in ('generator', 'functions'):
            backend, authority = case['providers'][kind], case['authorities'][kind]
            with backend.journal.database() as db:
                submissions = {row[0] for row in db.execute('SELECT submission FROM jobs')}
            identities = []
            for submission in sorted(submissions):
                item = {'kind': kind, 'evaluation': case['run_id'], 'backend_id': backend.backend_id, 'submission_id': submission}
                receipt['containers'].append(item)

                def core_state():
                    with read_database(case['store']) as db:
                        rows = list(db.execute('SELECT state_json FROM evaluation_executions WHERE backend_id=? AND submission_id=?',
                                               (backend.backend_id, submission)))
                    require(len(rows) == 1, 'Original Core execution is missing or ambiguous.')
                    return json.loads(rows[0][0])

                # The fixture deliberately has one failed feedback Function.
                clean_submission(backend, 'candidate' if kind == 'generator' else 'functions', submission,
                    authority, item, save, core_state, require_success=require_success and kind == 'generator',
                    prior=removed.get((backend.backend_id, submission)))
                identities.append(item['container_id'])
            marker = ('optpilot.candidate=' if kind == 'generator' else 'optpilot.backend=') + backend.backend_id
            receipt['inventories'].append(verify_final_inventory(authority, identities, marker))
            scopes.append((backend, authority, submissions, identities, marker))
        for backend, authority, submissions, identities, marker in scopes:
            with backend.journal.database() as db:
                require({row[0] for row in db.execute('SELECT submission FROM jobs')} == submissions,
                        'Provider admitted work during cleanup.')
            receipt['inventories'].append(verify_final_inventory(authority, identities, marker))
        receipt['confirmed'] = True
    except BaseException as error:
        receipt['errors'].append(f'{type(error).__name__}: {error}')
        raise
    finally:
        save()
    return receipt



def recover_and_cleanup(case, cancel_path, deadline):
    """Keep recovery/close evidence distinct from independently guarded removal."""
    attempt = new_attempt(case, 'recovery-cleanup')
    outcome = {'attempt_id': attempt.name, 'recovery_errors': [], 'cleanup_errors': [], 'native_cleanup': None}
    try:
        request_local_evaluation_cancel(state_dir=case['state'], run_id=case['run_id'])
        drive(case, cancel_path, deadline, cleanup=True)
    except BaseException as error:
        outcome['recovery_errors'].append(f'{type(error).__name__}: {error}')
    # A failed observer or evidence write must not skip the original sealed,
    # terminal, controller-lock and submission-lock checks for safe cleanup.
    try:
        outcome['native_cleanup'] = cleanup_case(case, require_success=False)
    except BaseException as error:
        outcome['cleanup_errors'].append(f'{type(error).__name__}: {error}')
    write_once_json(attempt / 'recovery-cleanup.json', outcome)
    return outcome


def qualify(root, image, docker, cancel_path):
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    deadline = time.monotonic() + QUALIFICATION_SECONDS
    cases, report = [], {'status': 'running', 'plan': plan(), 'cases': {}, 'cleanup_errors': []}
    write_json(root / 'plan.json', plan())
    try:
        for mode in ('success', 'cancel'):
            require(not cancel_path.exists() and time.monotonic() < deadline, 'Qualification budget already exhausted.')
            case = author(root / mode, mode, image, docker)
            cases.append(case)
            prepare_case(case)
            if mode == 'cancel':
                _, original = drive(case, cancel_path, deadline, pause=True)
                request_local_evaluation_cancel(state_dir=case['state'], run_id=case['run_id'])
                status, _ = drive(case, cancel_path, deadline, phase='cancel-resume')
                require(generator_identities(case) == original, 'Cancellation recovery allocated replacement Generator execution.')
                require(status['cancel']['settled_at'] is not None and status['procedure']['status'] == 'cancelled'
                        and status['procedure']['uncertainty'] is False, 'Original local cancellation did not settle.')
                case['original_generator_identities'] = original
                report['cases'][mode] = {'status': status, 'original_generator_identities': original}
            else:
                drive(case, cancel_path, deadline)
                report['cases'][mode] = verify_success(case)
            before = identity_snapshot(case)
            for _ in range(2):
                resume_local_evaluation(state_dir=case['state'], run_id=case['run_id'])
                require(identity_snapshot(case) == before, 'Sealed resume changed original identities.')
            report['cases'][mode]['native_cleanup'] = cleanup_case(case, require_success=mode == 'success')
            case['cleaned'] = True
            report['cases'][mode]['native_lifecycle'] = audit_lifecycle(case, report['cases'][mode]['native_cleanup'])
        report['status'] = 'passed'
    except BaseException as error:
        report.update(status='failed', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        for case in cases:
            if not case.get('cleaned') and 'providers' in case:
                try:
                    outcome = recover_and_cleanup(case, cancel_path, deadline)
                    result = report['cases'].setdefault(case['mode'], {})
                    result['recovery_errors'] = outcome['recovery_errors']
                    result['native_cleanup'] = outcome['native_cleanup']
                    report['cleanup_errors'].extend(case['mode'] + ': ' + item for item in outcome['cleanup_errors'])
                except BaseException as error:
                    report['cleanup_errors'].append(f'{case["mode"]}/cleanup evidence: {type(error).__name__}: {error}')
            for backend in case.get('providers', {}).values():
                reader = getattr(backend, '_engine_reader', None)
                if reader is not None:
                    try:
                        reader.close()
                    except BaseException as error:
                        report['cleanup_errors'].append(f'{case["mode"]}/reader: {type(error).__name__}: {error}')
        if report['cleanup_errors']:
            report['status'] = 'failed'
        report['native_cleanup_confirmed'] = not report['cleanup_errors'] and all(
            report['cases'].get(case['mode'], {}).get('native_cleanup', {}).get('confirmed') is True
            for case in cases if 'providers' in case)
        write_json(root / 'report.json', report)
