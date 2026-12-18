"""Emit two equal-valued real source records after the Candidate's handshake."""
from model import JobShopModel


class ContinuousJobShopModel(JobShopModel):
    def submit(self, state, call, request, emit):
        result = super().submit(state, call, request, emit)
        if call['operation'] == 'set_speed':
            if state['arrivals_pending']:
                raise ValueError('Candidate must observe original requests before changing speed.')
            state['speed_invocations'] = state.get('speed_invocations', 0) + 1
            state['temperature'] += 1
            for _ in range(2):
                emit({'type': 'event', 'event': 'temperature', 'data': {'value': state['temperature']}})
        return result
