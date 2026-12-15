"""Budget rejection/settlement/seal using real ledgers and explicit doubles.

This is not a native/controller acceptance test. The existing batch fixture
supplies already admitted call/measurement facts; transport and Procedure
observations are scripted. Real runner cleanup, budget gates and sealing run.
"""
from concurrent.futures import Future
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_batch_orchestration import HostDouble, ProcedureBackendDouble, TransportDouble
import test_joint_batch_function_budget as budget_fixture
from optpilot._batch_measurements import BatchMeasurementCoordinator
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._batch_services import BatchProcedureServices
from optpilot._content_identity import request_digest
from optpilot._evaluation_call_updates import reconcile_call_request
from optpilot._evaluation_executions import prepare_execution
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_requests import lookup_request, reconcile_request
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database, encode, read_database, transaction
from optpilot.definition_store import read_definition
from optpilot.evaluation_ledger import read_evaluation


class ClosingTransport(TransportDouble):
    """Explicit successful control/close observations; never a wire claim."""
    def submit(self, journal_id, *, timeout):
        request = lookup_request(self.store, journal_id)
        if request['method'] not in ('set_access', 'close'):
            return super().submit(journal_id, timeout=timeout)
        self.requests.append(request)
        if request['method'] == 'close':
            value = {'disconnected': True, 'terminated': True}
        else:
            params = request['params']
            with read_database(self.store) as db:
                position = db.execute('''SELECT s.last_position FROM evaluation_systems s
                    JOIN evaluation_connections c USING(system_id) WHERE c.connection_id=?''',
                    (request['connection_id'],)).fetchone()[0]
            value = {'assignment_id': params['assignment_id'], 'revision': params['expected_revision'] + 1,
                     'active': params['active'], 'boundary': {'position': position,
                         'wall_time': request['accepted_at'], 'system_time': None}}
        result = {'outcome': 'ok', 'value': value}
        reconcile_request(self.store, journal_id, result)
        with database(self.store) as db, transaction(db):
            progress = json.loads(db.execute('SELECT progress_json FROM evaluation_requests WHERE journal_id=?',
                                            (journal_id,)).fetchone()[0])
            progress['adapter_transport'] = {'binding': self.binding, 'received': {'result_digest': request_digest(result)}}
            db.execute('UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?', (encode(progress), journal_id))
        future = Future()
        future.set_result(lookup_request(self.store, journal_id))
        return future


class JointBudgetSealTests(unittest.TestCase):
    def test_eighth_request_denied_seven_original_holds_settle_and_runner_seals(self):
        fixture = budget_fixture.JointBatchFunctionBudgetTests()
        self.addCleanup(fixture.doCleanups)
        with patch('subprocess.Popen', side_effect=AssertionError('native process forbidden')), \
                patch('socket.socket', side_effect=AssertionError('native socket forbidden')):
            fixture.configure(7)
            store, run, batch = fixture.store, fixture.run, fixture.batch
            functions = [fixture.computation('metered-function-' + str(index)) for index in range(6)]
            for computation in functions:
                self.assertIsNone(fixture.compute(computation)['error'])
            snapshot = batch.broker.submit(batch.intent)
            journal = batch.call['adapter_journal_id']
            reconcile_request(store, journal, {'outcome': 'ok', 'value': snapshot})
            reconcile_call_request(store, batch.call['call_id'], adapter_journal_id=journal, coordinator_id='coordinator')
            denied = fixture.compute(fixture.computation('eighth-over-cap'))
            self.assertEqual(denied['error']['code'], 'budget_admission_rejected')
            self.assertEqual(denied['attempts'], [])
            self.assertEqual(len(fixture.functions.effects), 6)
            before = [fixture.function_hold(item)['execution_id'] for item in functions]
            for item in functions:
                fixture.compute(item)
            self.assertEqual([fixture.function_hold(item)['execution_id'] for item in functions], before)
            self.assertEqual(batch.make_broker().submit(batch.intent), snapshot)
            self.assertEqual(len(batch.backend.requests), 1)
            self.assertTrue(any(item['path'].startswith('budget_reservations/')
                                for item in evaluation_close_blockers(store, run)))

            host = HostDouble()
            host.provider_id, host.deployment = 'provider', batch.deployment
            transport = ClosingTransport(store, batch.env, host)
            coordinator = BatchMeasurementCoordinator(store, run, environment_version=batch.env,
                coordinator_id='coordinator', host=host, transport=transport, function_backend=fixture.functions)
            from optpilot._evaluation_records import register_message_stream
            for sender in coordinator.senders(batch.call['connection_id']):
                register_message_stream(store, connection_id=batch.call['connection_id'], sender_id=sender,
                                        coordinator_id='coordinator')
            runner = BatchEvaluationRunner.__new__(BatchEvaluationRunner)
            runner.store, runner.run_id, runner.coordinator = store, run, coordinator
            runner.evaluation = read_definition(store, fixture.version)['document']['spec']
            runner.procedure_id = read_evaluation(store, run)['procedure_run_id']
            runner.procedure_submission = 'offline-procedure-observation'
            execution = prepare_execution(store, submission_id=runner.procedure_submission,
                backend_binding={'adapter': batch.fixture.fixture.fixture.program, 'config': None, 'credentials': {}},
                backend_description={'backend_id': 'scripted-procedure', 'config_schema': True, 'input_schema': True,
                    'request_schema': True, 'result_schema': True, 'tools': {}, 'meters': {}}, input=None,
                prepared={'ready': True, 'issues': [], 'request': None, 'versions': [], 'estimates': {}},
                links=[{'kind': 'evaluation_run', 'id': run}, {'kind': 'program_run', 'id': runner.procedure_id}])
            runner.procedure_execution_id = execution['execution_id']
            runner.procedure_backend = ProcedureBackendDouble(status='succeeded')
            runner.function_backend = fixture.functions
            runner.handlers, runner.gateway = BatchProcedureServices(coordinator), SimpleNamespace(pump=Mock())
            runner._batch_broker, runner._function_budgets = batch.broker, True
            first = runner.step()
            self.assertIsNone(first['run']['sealed_at'])
            self.assertEqual(read_measurement(store, batch.call['measurement_id'])['status'], 'failed')
            batch.backend.final_usage = [{'cost_id': 'offline-simulation-count',
                'meter': 'docker_execution_count', 'amount': 1, 'record_ids': []}]
            fixture.functions.final_available = True
            final = runner.step()
            self.assertEqual(final['blockers'], [])
            self.assertIsNotNone(final['run']['sealed_at'])
            self.assertEqual(usage_total(store, run, 'docker_execution_count'),
                {'amount': 7, 'unit': 'executions', 'pending_cost_ids': []})
            with read_database(store) as db:
                holds = list(db.execute('SELECT closed_at FROM evaluation_budget_reservations WHERE evaluation_run_id=?', (run,)))
                scores = db.execute('SELECT COUNT(*) FROM evaluation_scores WHERE evaluation_run_id=?', (run,)).fetchone()[0]
            self.assertEqual(len(holds), 7)
            self.assertTrue(all(row[0] is not None for row in holds))
            self.assertEqual(scores, 0)
            self.assertEqual(runner.step(), final)


if __name__ == '__main__':
    unittest.main()
