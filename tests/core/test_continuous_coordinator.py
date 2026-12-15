"""Continuous observation coordination over the ledger and provider doubles."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_continuous_observations as ledger
import test_evaluation_system_requests as request_fixture
from optpilot.evaluation_ledger import read_evaluation
from test_function_runtime import BackendDouble, raw_output
from optpilot._candidate_delivery import authorized_program_input
from optpilot._continuous_observations import read_continuous_scopes
from optpilot._evaluation_computations import read_computation
from optpilot._evaluation_program_messages import read_program_messages, record_program_message
from optpilot._evaluation_projections import _saved_plan, read_projection
from optpilot._evaluation_store import read_json
from optpilot._evaluation_system_requests import ingest_system_request
from optpilot._experiment_store import database
from optpilot._interaction_coordinator import InteractionCoordinator
import optpilot._candidate_services as services


class ContinuousCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.f = ledger.ContinuousObservationTests()
        original_admit = request_fixture.admit_evaluation
        def admit(store, run_id, **kwargs):
            fixture = self.f.f.f.f
            self.permissions = BackendDouble(fixture)
            self.permissions.output = raw_output('true')
            resolution = services.candidate_service_resolution(store,
                evaluation_version=read_evaluation(store, run_id)['evaluation'],
                environment_version=fixture.fixture.environment, permission_backend=self.permissions)
            return original_admit(store, run_id, **{**kwargs, 'resolution': {'candidate_services': resolution}})
        with patch.object(request_fixture, 'admit_evaluation', admit):
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store, self.actor = self.f.store, self.f.actor
        fixture = self.f.f.f.f
        self.backend = BackendDouble(fixture)
        self.backend.output = raw_output('3')
        self.connection = 'interactive-connection'
        self.program = Mock()
        self.program.receive.return_value = []
        self.program.deliver.side_effect = lambda actor, envelope: {
            'message_id': envelope['message_id'], 'sequence': envelope['sequence'], 'phase': 'sent'}
        self.c = self.coordinator()

    def coordinator(self):
        fixture = self.f.f.f.f
        host = SimpleNamespace(provider_id='scripted', deployment={},
                               session_metadata=lambda connection: {'sender_id': 'interactive-sender'})
        transport = SimpleNamespace(environment_version=fixture.fixture.environment,
                                    binding={'provider_id': 'scripted', 'deployment': {}})
        c = InteractionCoordinator(self.store, fixture.run, environment_version=fixture.fixture.environment,
            coordinator_id='coordinator', host=host, transport=transport, function_backend=self.backend, candidates=self.program)
        c.senders = lambda connection: ['interactive-sender']
        c.poll = Mock(side_effect=lambda connection: self.f.poll(30))
        c.refresh_calls = Mock()
        return c

    def projections(self):
        with database(self.store) as db:
            return [read_projection(self.store, row[0]) for row in db.execute(
                "SELECT computation_id FROM evaluation_computations WHERE purpose='decision_observe' ORDER BY rowid")]

    def observation_messages(self):
        return [item for item in read_program_messages(self.store, self.actor, direction='outbound')
                if item['envelope']['payload']['type'] == 'observation']

    def test_tick_routes_original_initial_then_real_records(self):
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 1}, at=12)
        handle, original = self.f.f.request(at=13)
        self.f.poll(14)
        self.c.tick_channels()
        self.assertEqual(sorted(row['cause']['trigger']['kind'] for row in self.projections()), ['join', 'request'])
        initial = next(row for row in self.projections() if row['cause']['trigger']['kind'] == 'request')
        self.assertEqual(initial['source']['input']['context']['read_at']['position'], 2)
        first_record = self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 2}, at=15)
        self.f.poll(16)
        self.c.tick_channels()
        update = next(row for row in self.projections() if row['cause']['trigger'].get('record_id') == first_record
                      and row['cause']['trigger'].get('reply_handle') == handle)
        self.assertEqual(update['cause']['trigger']['original_record_id'], original)
        self.assertEqual(update['source']['input']['sources']['request']['value'], 17)
        self.assertEqual(update['source']['input']['sources']['latest']['value']['payload']['data'], 2)
        record = self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 2}, at=17)
        self.f.poll(18)
        self.c.tick_channels()
        updates = [row for row in self.projections() if row['cause']['trigger'].get('record_id') == record]
        self.assertEqual(len(updates), 2)  # proactive + original request, same fact
        self.assertEqual(len({row['cause']['identity'] for row in updates}), 2)
        self.assertTrue(all(row['delivery'] is not None for row in self.projections()))
        effects = set(self.backend.effects)
        envelopes = [row['envelope'] for row in self.observation_messages()]
        self.c = self.coordinator()  # recovered controller has no scheduling cursor
        self.c.tick_channels()
        self.assertEqual(self.backend.effects, effects)
        self.assertEqual([row['envelope'] for row in self.observation_messages()], envelopes)
        self.c.poll.assert_not_called()

    def test_pending_scope_does_not_starve_channels_or_start_next_record(self):
        self.f.poll(12)
        self.backend.state, self.backend.result_status = 'running', 'pending'
        self.c.tick_channels()
        admitted = self.projections()[0]
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 1}, at=13)
        self.c.tick_channels()
        self.assertEqual(len(self.projections()), 1)
        self.assertEqual(len(self.backend.effects), 1)
        self.assertEqual(self.program.receive.call_count, 2)
        self.backend.state, self.backend.result_status = 'succeeded', 'available'
        self.c.tick_channels()  # settle the head only
        self.assertEqual(len(self.projections()), 1)
        self.c.tick_channels()  # now the matching source record is eligible
        self.assertEqual(len(self.projections()), 2)
        self.assertEqual(len(self.backend.effects), 2)
        self.assertEqual(self.projections()[0]['computation_id'], admitted['computation_id'])

    def test_closed_request_pending_calculation_is_recovered_then_suppressed(self):
        handle, _ = self.f.f.request(at=13)
        self.f.poll(14)
        self.backend.state, self.backend.result_status = 'running', 'pending'
        self.c.tick_channels()
        original = next(row for row in self.projections() if row['cause']['trigger']['kind'] == 'request')
        attempts = read_computation(self.store, original['computation_id'])['attempts']
        closed = self.f.f.f.record({'type': 'request_closed', 'request_id': 'r1', 'reason': 'expired'}, at=15)
        ingest_system_request(self.store, closed, coordinator_id='coordinator', at=15)
        self.assertNotIn(handle, [scope['reply_handle'] for scope in read_continuous_scopes(self.store, self.c.run_id, self.connection)])
        self.backend.state, self.backend.result_status = 'succeeded', 'available'
        self.c = self.coordinator()
        self.c.tick_channels()
        recovered = read_projection(self.store, original['computation_id'])
        self.assertIsNotNone(recovered['finished_at'])
        self.assertIsNone(recovered['delivery'])
        self.assertEqual(read_computation(self.store, original['computation_id'])['attempts'], attempts)
        with database(self.store) as db:
            issues = [read_json(db, row[0]) for row in db.execute(
                "SELECT evidence_blob FROM evaluation_evidence_issues WHERE kind='projection_delivery_suppressed'")]
        self.assertTrue(any(issue['projection_id'] == original['projection_id'] for issue in issues))
        self.assertEqual(len(self.backend.effects), 2)  # same proactive + request attempts

    def test_settled_observation_cache_skips_only_after_validation_and_resets_on_restart(self):
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 1}, at=12)
        self.f.f.request(at=13)
        self.f.poll(14)
        self.c.tick_channels()
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 2}, at=15)
        self.f.poll(16)
        self.c.tick_channels()
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 3}, at=17)
        self.f.poll(18)
        self.c.tick_channels()
        self.c = self.coordinator()
        self.c.tick_channels()
        settled = set(self.c._settled_observations)
        self.assertTrue(settled)

        # The active coordinator has already validated each immutable plan and its durable delivery.
        def forbid_cached_read(db, row):
            if row['computation_id'] in settled:
                raise AssertionError('warm cache reread')
            return _saved_plan(db, row)
        with patch('optpilot._interaction_coordinator._saved_plan', side_effect=forbid_cached_read):
            self.c.recover_revoked_observations()

        # A recovered coordinator starts cold and repeats the original integrity checks.
        recovered = self.coordinator()
        with patch('optpilot._interaction_coordinator._saved_plan', wraps=_saved_plan) as validate:
            recovered.recover_revoked_observations()
        validated_ids = {call.args[1]['computation_id'] for call in validate.call_args_list}
        self.assertTrue(settled <= validated_ids)
        self.assertTrue(settled <= recovered._settled_observations)

    def test_multiple_live_requests_do_not_need_poll_driven_updates(self):
        self.f.f.request(name='r1', at=13)
        self.f.f.request(name='r2', at=14)
        self.c.tick_channels()
        self.c.tick_channels()
        self.c.poll.assert_not_called()
        self.assertEqual(sorted(row['cause']['trigger']['kind'] for row in self.projections()),
                         ['join', 'request', 'request'])

    def test_resume_keeps_its_upper_cut_and_rechecks_continuous_request_authority(self):
        handle, _ = self.f.f.request(at=13)
        self.f.poll(14)
        self.c.tick_channels()
        ordinary = set(self.c._sent_messages)
        gateway = services.CandidateServiceGateway(self.store, self.c.run_id, self.permissions, coordinator_id='coordinator')
        record_program_message(self.store, self.actor, 'inbound', {
            'message_id': 'resume', 'sequence': 1, 'payload': {'type': 'resume', 'after_sequence': 0}})
        saved = gateway.advance(self.actor, 'resume')
        upper = saved['resume']['upper_sequence']
        self.assertTrue(ordinary)
        original_page = gateway.replay_page(saved['journal_id'])
        self.assertTrue(any(item['envelope'] is not None and (self.actor, item['message_id']) in ordinary for item in original_page))
        self.f.f.f.record({'type': 'event', 'event': 'sensor', 'data': 3}, at=31)
        self.f.poll(32)
        self.c.continuous_observations(self.connection)
        later = [row for row in self.observation_messages() if row['sequence'] > upper]
        self.assertEqual(len(later), 2)
        closed = self.f.f.f.record({'type': 'request_closed', 'request_id': 'r1', 'reason': 'expired'}, at=33)
        ingest_system_request(self.store, closed, coordinator_id='coordinator', at=33)
        page = gateway.replay_page(saved['journal_id'])
        self.assertTrue(all(item['sequence'] <= upper for item in page))
        request_ids = {row['message_id'] for row in self.observation_messages()
                       if row['envelope']['payload'].get('reply_handle') == handle and row['sequence'] <= upper}
        for item in page:
            if item['message_id'] in request_ids:
                self.assertIsNone(item['envelope'])
            receipt = None if item['envelope'] is None else {
                'replay_id': item['replay_id'], 'message_id': item['message_id'], 'sequence': item['sequence'], 'phase': 'sent'}
            saved = gateway.ack_replay(saved['journal_id'], item['sequence'], delivery_receipt=receipt)
        self.assertEqual(saved['resume']['upper_sequence'], upper)
        self.assertEqual(saved['resume']['cursor'], upper)
        self.assertEqual({item['phase'] for item in saved['resume']['receipts'] if item['message_id'] in request_ids}, {'filtered'})
        self.assertTrue(all(authorized_program_input(self.store, self.actor, row['message_id']) is None
                            for row in later if row['envelope']['payload'].get('reply_handle') == handle))

    def test_frozen_service_contract_covers_new_current_gate_and_proof_sources(self):
        implementation = services._implementation(self.store)
        self.assertTrue({'continuous_observations', 'projections', 'sources'} <= implementation.keys())
        gateway = object.__new__(services.CandidateServiceGateway)
        gateway.store, gateway.permission_backend = self.store, None
        resolution = {'implementation': implementation}
        gateway._current_contract(resolution)
        changed = dict(implementation)
        changed['continuous_observations'] = implementation['delivery']
        with patch.object(services, '_implementation', return_value=changed), self.assertRaisesRegex(ValueError, 'frozen admission'):
            gateway._current_contract(resolution)


if __name__ == '__main__':
    unittest.main()
