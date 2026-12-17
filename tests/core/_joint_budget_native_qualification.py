"""Explicit minimal joint budget qualification, never auto-discovered native work.

One fixed value Candidate: six Functions then one simulation. The next service
permission is denied before submission. Expected measurement failure is a
cleanup result, not a successful Score. Launch only from the frozen launcher.
"""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import shutil
import tempfile
import time
from unittest.mock import patch

from _batch_real_fixture import build_batch_job_shop, FIXTURE
from _joint_budget_native_audit import CLIAuthority, audit_cli_execution
from _local_generator_native_audit import provider_snapshot
from _simcraft_shared_native_guard import clean_submission, require, verify_final_inventory, write_json
from optpilot._evaluation_budget_reservations import find_budget_reservation
from optpilot._evaluation_computations import read_computation
from optpilot._evaluation_executions import _owner, _read_execution
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import read_database
from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import read_evaluation
from optpilot.local_evaluation import (
    _controller_lock, _providers, inspect_local_deployment, local_evaluation_status,
    prepare_local_evaluation, request_local_evaluation_cancel, resume_local_evaluation,
)
from optpilot.procedure_services import ProcedureServiceGateway

QUALIFICATION_SECONDS = 180
SUPERVISOR_SECONDS = 300
COUNT = 'docker_execution_count'

PROCEDURE_MAIN = '''
def main():
    start = read()
    if start.get('type') != 'program_started' or start.get('role') != 'procedure':
        raise ValueError('Expected original Procedure start.')
    options, evaluation = start['options'], start['evaluation']
    prefix = start['program_run_id'] + ':joint-count:'
    opened = service(prefix + 'open', 'open_system', {
        'environment': 'job_shop', 'initial': options['initial'], 'events': []})
    candidate = service(prefix + 'candidate', 'start_candidate', {
        'participant': 'shortest_first', 'candidate': evaluation['participants']['shortest_first'],
        'task': options['task']})
    measurement = service(prefix + 'measure', 'measure', {'request': {
        'submission_id': prefix + 'measurement', 'participant': 'shortest_first', 'purpose': 'final',
        'candidate_run_id': candidate, 'instance': options['instance'], 'connection_id': opened['connection_id']}})
    identity = prefix + 'over-quota'
    request = {'id': identity, 'method': 'end_measurement',
               'params': {'measurement_id': measurement, 'reason': 'procedure'}}
    # Exact retry uses the same service/computation identity and must not create
    # an eighth native execution. The normal service helper also retries once.
    print(json.dumps(request), flush=True)
    print(json.dumps(request), flush=True)
    while True:
        reply = read()
        if reply.get('id') != identity:
            old = COMPLETED.get(reply.get('id'))
            if old is None or (reply.get('outcome') != 'unconfirmed' and reply != old):
                raise RuntimeError('Conflicting original service acknowledgement.')
            continue
        if reply['outcome'] == 'unconfirmed':
            continue
        if reply['outcome'] != 'rejected' or reply.get('error', {}).get('code') != 'permission_denied':
            raise RuntimeError('Expected pre-submit quota rejection: ' + str(reply))
        sys.stderr.write('EXPECTED_JOINT_QUOTA_REJECTION\\n')
        return

if __name__ == '__main__':
    main()
'''


def plan():
    return {'qualification_seconds': QUALIFICATION_SECONDS, 'supervisor_seconds': SUPERVISOR_SECONDS,
        'cleanup_initial_wait_seconds': 300, 'cleanup_pending_seconds': 30,
        'start_disk_bytes': 8 * 1024**3, 'runtime_disk_bytes': 5 * 1024**3,
        'quota': 7, 'expected_simulations': 1, 'expected_functions': 6, 'expected_score_count': 0,
        'max_observed_submissions': 10, 'observation_ceiling_is_hard': False,
        'denial': 'eighth metered request before provider submission',
        'pause': 'original simulation has full native ID and Core reservation; cooperative controller pause',
        'measurement_outcome': 'failed by internal executor cleanup after expected permission denial',
        'cleanup': 'independent, original controller/submission locks and exact terminal IDs',
        'provider_transport': 'unchanged CLI; separate read-only Engine authority for cleanup',
        'native_started': False}


def exact_count_report(usage):
    """Convert only this verified integral count; never round Decimal usage."""
    amount = usage.get('amount')
    require(type(amount) in (int, Decimal) and not isinstance(amount, bool), 'Joint count must be exact.')
    if isinstance(amount, Decimal):
        require(amount.is_finite() and amount == amount.to_integral_value(), 'Joint count must be finite and integral.')
    require(usage == {'amount': 7, 'unit': 'executions', 'pending_cost_ids': []}, 'Joint total differs.')
    return {**usage, 'amount': int(amount)}


def author(root, image, docker):
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    store, state = root / 'store', root / 'local'
    backend = DockerExecutionBackend(root / 'simulation', resource_store=store, image_id=image,
        docker_command=docker, timeout_seconds=15, max_output_bytes=65536, meter_execution_count=True)
    adapter = freeze_batch_adapter_program(store)

    def compose(path):
        with tempfile.TemporaryDirectory() as temporary:
            original = materialize_resource(store, adapter['source'], Path(temporary) / 'core')
            shutil.copytree(original, path, dirs_exist_ok=True)

    fixture = build_batch_job_shop(store, backend_binding=backend.binding,
        adapter_program=lambda source: {**adapter, 'source': source}, compose_environment=compose,
        budget_limits=[{'meter': COUNT, 'limit': 7, 'enforcement': mode} for mode in ('admission', 'hard')])
    source = root / 'procedure'
    source.mkdir()
    shared = (FIXTURE / 'procedure/procedure.py').read_text().split('\ndef main():', 1)[0]
    (source / 'procedure.py').write_text(shared + PROCEDURE_MAIN)
    document = deepcopy(fixture['documents']['evaluation'])
    document['spec']['participants'] = {'shortest_first': fixture['refs']['shortest_first']}
    document['spec']['assignments'] = [document['spec']['assignments'][0]]
    document['spec']['procedure']['source'] = freeze_directory(store, source)
    evaluation = register_definition(store, document, artifact_id='joint-budget-seven')['ref']
    return {'root': root, 'store': store, 'state': state, 'run_id': 'joint-budget-seven',
        'evaluation_ref': evaluation, 'runtime': fixture['runtime'], 'fixture': fixture,
        'deployment': {'initializationSchema': fixture['schemas']['problem'], 'functions': {
            'imageId': image, 'dockerCommand': docker, 'timeoutSeconds': 15,
            'maxOutputBytes': 65536, 'meterExecutionCount': True}}}


def arguments(case):
    return {key: case[key] for key in ('evaluation_ref', 'runtime', 'deployment')} | {
        'state_dir': case['state'], 'profile': 'batch', 'environment': 'job_shop'}


def prepare(case):
    review = inspect_local_deployment(case['store'], **arguments(case))
    write_json(case['root'] / 'deployment-review.json', review)
    require(review['ready'], 'Exact local deployment not ready.')
    for _ in range(2):
        prepare_local_evaluation(case['store'], **arguments(case), run_id=case['run_id'],
                                 expected_deployment_id=review['deployment_id'])
    before = read_evaluation(case['store'], case['run_id'])
    require(before['admitted_at'] is None and before['procedure_run_id'] is None, 'Prepare launched authored work.')
    with read_database(case['store']) as db:
        require(db.execute('SELECT COUNT(*) FROM evaluation_executions').fetchone()[0] == 0,
                'Review/prepare created native execution records.')
    _, providers, _ = _providers(case['store'], case['state'], case['evaluation_ref'], 'job_shop', case['deployment'])
    case['providers'] = dict(zip(('simulation', 'functions', 'procedure'), providers))
    case['authorities'] = {}
    for kind in ('simulation', 'functions'):
        case['authorities'][kind] = CLIAuthority(case['providers'][kind])
    write_json(case['root'] / 'prepared.json', before)


def simulation_identity(case):
    with read_database(case['store']) as db:
        rows = list(db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id LIKE 'batch:%'"))
        if not rows:
            return None
        require(len(rows) == 1, 'More than one simulation execution.')
        execution = _read_execution(db, rows[0][0])
    if not execution['backend_execution_id'] or execution['state']['uncertainty']:
        return None
    hold = find_budget_reservation(case['store'], execution['backend_id'], execution['submission_id'])
    require(hold is not None and hold['execution_id'] == execution['execution_id'] and hold['staged_at'] is not None,
            'Original simulation reservation not staged before native effect.')
    backend = case['providers']['simulation']
    with backend.journal.lock(execution['submission_id']):
        provider, job, evidence, submissions = provider_snapshot(backend, execution['submission_id'])
    require(submissions == {execution['submission_id']} and job['data']['container_id'] == execution['backend_execution_id']
            and any(row['kind'] == 'start_receipt' for row in evidence), 'Original provider identity/start missing.')
    return {'execution_id': execution['execution_id'], 'submission_id': execution['submission_id'],
        'backend_id': execution['backend_id'], 'native_id': execution['backend_execution_id'],
        'request_digest': execution['request_digest'], 'reservation_id': hold['reservation_id'],
        'reservation_plan': hold['plan'], 'procedure_run_id': read_evaluation(case['store'], case['run_id'])['procedure_run_id']}


def drive(case, cancel_path, deadline, *, pause=False, cleanup=False):
    milestone, requested = None, False
    # Restrict pump to one already queued service per iteration during the pause
    # phase. This controls test scheduling only; all real handlers still run.
    original = ProcedureServiceGateway.pump

    def one_request(gateway, host, submission_id, *, limit=50):
        return original(gateway, host, submission_id, limit=1)

    def control():
        nonlocal milestone, requested
        if not cleanup and ((cancel_path is not None and cancel_path.exists()) or time.monotonic() >= deadline):
            if not requested:
                request_local_evaluation_cancel(state_dir=case['state'], run_id=case['run_id'])
                requested = True
        if pause and not requested:
            milestone = simulation_identity(case)
            return milestone is not None
        return False

    phase = 'cleanup-resume' if cleanup else 'pause' if pause else 'resume'
    with patch.object(ProcedureServiceGateway, 'pump', one_request) if pause else _nullcontext():
        status = resume_local_evaluation(state_dir=case['state'], run_id=case['run_id'],
                                        cancel_event=control, poll_seconds=.05)
    write_json(case['root'] / (phase + '.json'), {'status': status, 'milestone': milestone,
                                               'qualification_cancel_requested': requested})
    require(not requested, 'Qualification time/resource window requested cancellation.')
    if pause:
        require(milestone is not None and status['evaluation']['sealed_at'] is None
                and status['cancel']['requested_at'] is None, 'No original unsealed pause milestone.')
    else:
        require(status['evaluation']['sealed_at'] is not None, 'Original Evaluation did not seal.')
    return milestone


from contextlib import nullcontext as _nullcontext


def verify_result(case, original):
    status = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
    require(status['evaluation']['sealed_at'] is not None and status['procedure'] == {'status': 'succeeded', 'uncertainty': False}
            and status['cancel']['requested_at'] is None, 'Expected Procedure completion/seal missing.')
    require(simulation_identity(case) == original, 'Original simulation/quota identity changed after recovery.')
    with read_database(case['store']) as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM evaluation_computations WHERE evaluation_run_id=?', (case['run_id'],))]
        calls = [json.loads(row[0]) for row in db.execute('SELECT state_json FROM evaluation_calls')]
        measurements = [dict(row) for row in db.execute('SELECT status,closing_reason FROM evaluation_measurements')]
        holds = [dict(row) for row in db.execute('SELECT * FROM evaluation_budget_reservations')]
        score_count = db.execute('SELECT COUNT(*) FROM evaluation_scores').fetchone()[0]
        requests = [dict(row) for row in db.execute("SELECT * FROM evaluation_requests WHERE channel='service' AND method='end_measurement'")]
    computations = [read_computation(case['store'], row['computation_id']) for row in rows]
    denied = [row for row in computations if row['error'] is not None]
    require(len(computations) == 7 and len(denied) == 1 and denied[0]['attempts'] == []
            and denied[0]['error']['code'] == 'budget_admission_rejected', 'Expected eighth request pre-submit rejection missing.')
    require(len(requests) == 1 and denied[0]['cause_journal_id'] == requests[0]['journal_id'], 'Rejected service exact retry duplicated identity.')
    require(len(holds) == 7 and all(row['closed_at'] is not None for row in holds), 'Seven original reservations not settled.')
    usage = exact_count_report(usage_total(case['store'], case['run_id'], COUNT))
    require(len(calls) == 1 and calls[0]['status'] == 'succeeded' and calls[0]['result']['makespan'] == 23
            and measurements == [{'status': 'failed', 'closing_reason': 'failed'}] and score_count == 0,
            'Expected real call/failed measurement/no Score outcome differs.')
    before = read_evaluation(case['store'], case['run_id'])
    resume_local_evaluation(state_dir=case['state'], run_id=case['run_id'])
    require(read_evaluation(case['store'], case['run_id']) == before, 'Sealed resume changed original Evaluation.')
    result = {'status': 'passed', 'usage': usage, 'rejected_computation': denied[0], 'measurements': measurements,
              'calls': calls, 'score_count': score_count, 'original_identity': original, 'sealed_resume_unchanged': True,
              'count_serialization': 'Verified finite integral quota usage is converted exactly to JSON integer; other Decimal values are unsupported.'}
    write_json(case['root'] / 'business-result.json', result)
    return result


def cleanup_and_audit(case, *, passing):
    receipt = {'confirmed': False, 'containers': [], 'procedures': [], 'inventories': [], 'errors': []}
    path = case['root'] / 'native-cleanup.json'
    save = lambda: write_json(path, receipt)
    audit_inputs, audit_errors = [], []
    with _controller_lock(case['state']):
        try:
            status = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
            require(status['evaluation']['sealed_at'] is not None, 'Unsealed original work is retained.')
            procedure = case['providers']['procedure']
            with procedure.store.database() as db:
                jobs = [dict(row) for row in db.execute('SELECT submission,native_id FROM runs')]
            for job in jobs:
                observed = procedure.inspect(job['submission'], job['native_id'])
                receipt['procedures'].append({**job, 'state': observed})
                save()
                require(observed['status'] in {'succeeded', 'failed', 'cancelled', 'rejected'}
                        and observed['uncertainty'] is False and observed['native']['broker_alive'] is False,
                        'Original Procedure/broker terminal state unconfirmed.')
            for kind in ('simulation', 'functions'):
                try:
                    backend, authority = case['providers'][kind], case['authorities'][kind]
                    with backend.journal.database() as db:
                        submissions = {row[0] for row in db.execute('SELECT submission FROM jobs')}
                except BaseException as error:
                    receipt['errors'].append(kind + ' provider: ' + f'{type(error).__name__}: {error}')
                    save()
                    continue
                identities = []
                if passing and len(submissions) != (1 if kind == 'simulation' else 6):
                    audit_errors.append(kind + ': native provider submission count differs.')
                for submission in sorted(submissions):
                    item = {'kind': kind, 'evaluation': case['run_id'], 'backend_id': backend.backend_id, 'submission_id': submission}
                    receipt['containers'].append(item)

                    def core_state():
                        # clean_submission invokes this while holding the
                        # original submission lock, before any inspect/rm.
                        with read_database(case['store']) as db:
                            rows = list(db.execute('SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?',
                                (backend.backend_id, submission)))
                            require(len(rows) == 1, 'Original Core ownership missing.')
                            execution = _read_execution(db, rows[0][0])
                            owner = _owner(db, execution['links'], execution['cause_journal_id'], execution['execution_id'])[1]
                        job = backend.journal.read(submission)
                        require(owner == case['run_id'] and execution['backend_id'] == backend.backend_id
                                and execution['submission_id'] == submission and job is not None
                                and execution['request'] == job['request']
                                and execution['backend_execution_id'] == job['container_id']
                                and execution['state'] == job['status'],
                                'Original Evaluation/request/native ownership differs; retained.')
                        return execution['state']

                    try:
                        clean_submission(backend, 'functions', submission, authority, item, save, core_state, require_success=False)
                        identities.append(item['container_id'])
                    except BaseException as error:
                        item['error'] = f'{type(error).__name__}: {error}'
                        receipt['errors'].append(kind + '/' + submission + ': ' + item['error'])
                        save()
                        continue
                    if passing:
                        try:
                            with backend.journal.lock(submission), read_database(case['store']) as db:
                                provider, job, evidence, actual = provider_snapshot(backend, submission)
                                require(actual == submissions, 'Provider submissions changed during cleanup.')
                                row = db.execute('SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?',
                                                 (backend.backend_id, submission)).fetchone()
                                execution = _read_execution(db, row[0])
                                execution['evaluation_owner'] = _owner(db, execution['links'], execution['cause_journal_id'], execution['execution_id'])[1]
                                inputs = {'owner': case['run_id'], 'provider': provider, 'job': job, 'execution': execution,
                                          'evidence': evidence, 'cleanup': deepcopy(item), 'authority': authority.expected}
                            # Pure-audit failure must not interrupt cleanup.
                            audit_inputs.append(inputs)
                        except BaseException as error:
                            audit_errors.append(f'{kind}/{submission}: {type(error).__name__}: {error}')
                try:
                    receipt['inventories'].append(verify_final_inventory(authority, identities, 'optpilot.backend=' + backend.backend_id))
                    with backend.journal.database() as db:
                        require({row[0] for row in db.execute('SELECT submission FROM jobs')} == submissions,
                                'Provider admitted new work during cleanup.')
                except BaseException as error:
                    receipt['errors'].append(kind + ' inventory: ' + f'{type(error).__name__}: {error}')
                    save()
            receipt['confirmed'] = not receipt['errors']
        except BaseException as error:
            receipt['errors'].append(f'{type(error).__name__}: {error}')
            raise
        finally:
            save()
    audits, errors = [], audit_errors
    for index, inputs in enumerate(audit_inputs):
        try:
            write_json(case['root'] / ('audit-input-' + str(index) + '.json'), inputs)
            audits.append(audit_cli_execution(**inputs))
        except BaseException as error:
            errors.append(f'{type(error).__name__}: {error}')
    write_json(case['root'] / 'native-audit.json', {'status': 'failed' if errors else 'passed' if passing else 'not_qualified',
                                                 'executions': audits, 'errors': errors})
    receipt['audit_errors'] = errors
    save()
    return receipt


def qualify(root, image, docker, cancel_path):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = {'status': 'running', 'plan': plan(), 'errors': [], 'native_cleanup_confirmed': False}
    write_json(root / 'report.json', report)
    case = author(root / 'case', image, docker)
    deadline, passing = time.monotonic() + QUALIFICATION_SECONDS, False
    try:
        prepare(case)
        original = drive(case, cancel_path, deadline, pause=True)
        drive(case, cancel_path, deadline)
        report['business'] = verify_result(case, original)
        passing = True
    except BaseException as error:
        report['errors'].append(f'{type(error).__name__}: {error}')
    finally:
        if 'providers' in case:
            try:
                status = local_evaluation_status(state_dir=case['state'], run_id=case['run_id'])
                if status['evaluation']['sealed_at'] is None:
                    request_local_evaluation_cancel(state_dir=case['state'], run_id=case['run_id'])
                    drive(case, cancel_path, deadline, cleanup=True)
                receipt = cleanup_and_audit(case, passing=passing)
                report['native_cleanup_confirmed'] = receipt['confirmed']
                report['errors'].extend(receipt['errors'])
                report['errors'].extend(receipt.get('audit_errors', []))
            except BaseException as error:
                report['errors'].append('cleanup: ' + f'{type(error).__name__}: {error}')
            finally:
                for authority in case.get('authorities', {}).values():
                    authority.close()
        report['status'] = 'passed' if passing and report['native_cleanup_confirmed'] and not report['errors'] else 'failed'
        write_json(root / 'report.json', report)
    require(report['status'] == 'passed', 'Qualification failed; preserved original report and resources.')
    return report
