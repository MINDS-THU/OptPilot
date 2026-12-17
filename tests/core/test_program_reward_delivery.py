"""A final Reward and end notice keep their ownership and delivery order."""

import unittest
from unittest.mock import Mock

from optpilot._candidate_delivery import authorized_program_input
from optpilot._evaluation_measurements import finish_measurement
from optpilot._evaluation_program_messages import append_program_message, read_program_messages
from optpilot._interaction_coordinator import InteractionCoordinator
from test_evaluation_schedules import COORDINATOR, EvaluationSchedulesTests, boundary


class ProgramRewardDeliveryTest(unittest.TestCase):
    def setUp(self):
        fixture = EvaluationSchedulesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.store, self.actor, self.measurement = fixture.store, fixture.f.actor, fixture.measurement
        self.coordinator = InteractionCoordinator.__new__(InteractionCoordinator)
        self.coordinator.store = self.store
        self.coordinator.candidates = Mock()
        self.coordinator._sent_messages = set()
        self.coordinator._outbound_sent_through = {}

    def terminal_frames(self):
        return [message['envelope']['payload'] for message in read_program_messages(self.store, self.actor, direction='outbound')
                if message['envelope']['payload']['type'] in ('reward', 'measurement_ended')]

    def test_exact_published_reward_is_retried_before_end(self):
        staged = self.f.prepare_end(boundary(0, 15), 15)
        with self.assertRaisesRegex(ValueError, 'confirmed original end'):
            append_program_message(self.store, self.actor, 'early-end', {'type': 'measurement_ended',
                'measurement_id': self.measurement, 'reason': staged['closing_reason']}, at=16)
        saved = self.f.run_schedule(self.f.plan({'kind': 'end'}), 0, 17)
        payload = {'type': 'reward', 'measurement_id': self.measurement, 'decision': 'choose',
                   'reward_id': saved['computation_id'], 'data': 0, 'final': True}
        key = 'reward:' + saved['computation_id']
        for forged in ({**payload, 'data': 1}, {**payload, 'final': False}):
            with self.assertRaisesRegex(ValueError, 'original successful scheduled computation'):
                append_program_message(self.store, self.actor, key, forged, at=18)
        self.coordinator._send_reward(staged, saved)
        self.coordinator._send_reward(staged, saved)
        self.assertEqual(self.terminal_frames(), [payload])
        self.assertEqual(authorized_program_input(self.store, self.actor, key)['payload'], payload)
        finish_measurement(self.store, self.measurement, **COORDINATOR)
        self.coordinator.end_notices(self.actor)
        self.assertEqual([frame['type'] for frame in self.terminal_frames()], ['reward', 'measurement_ended'])
        sent = []

        def deliver(actor, envelope):
            sent.append(envelope['payload']['type'])
            result = {field: envelope[field] for field in ('message_id', 'sequence')}
            return {**result, 'phase': 'queued' if envelope['message_id'] == key else 'sent'}

        self.coordinator.candidates.deliver.side_effect = deliver
        self.coordinator.deliver(self.actor)
        self.assertEqual(sent, ['program_started', 'measurement_started', 'reward'])

    def test_failed_final_has_no_reward_and_notifies_failed(self):
        staged = self.f.prepare_end(boundary(0, 15), 15)
        saved = self.f.run_schedule(self.f.plan({'kind': 'end'}), 'bad value', 17)
        self.coordinator._send_reward(staged, saved)
        finished = finish_measurement(self.store, self.measurement, **COORDINATOR)
        self.assertEqual(finished['closing_reason'], 'procedure')
        self.coordinator.end_notices(self.actor)
        self.assertEqual(self.terminal_frames(), [{'type': 'measurement_ended', 'measurement_id': self.measurement, 'reason': 'failed'}])


if __name__ == '__main__':
    unittest.main()
