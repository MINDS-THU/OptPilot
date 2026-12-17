"""Read-only assertions tying a shared queue measurement to original receipts."""
import json

from optpilot._evaluation_advances import _validated_system_advance, _wire
from optpilot._evaluation_callback_proofs import authenticated_poll_boundary
from optpilot._evaluation_records import _callback_creator, _record_view
from optpilot._evaluation_requests import _read_request


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _one(rows, message):
    values = list(rows)
    require(len(values) == 1, message)
    return values[0]


def verify_measurement_evidence(db, measurement_id, history, *, ticks):
    """Validate clocks as original observations, without changing the end cut.

    The caller supplies one database snapshot. This helper never opens a store,
    mutates evidence, or substitutes a reported clock for a Core position cut.
    """
    require(ticks in ([1, 2], [3, 4]), 'Unexpected shared fixture tick pair')
    measurement = dict(_one(db.execute('SELECT * FROM evaluation_measurements WHERE measurement_id=?',
                                       (measurement_id,)), 'Original measurement is missing'))
    connection = dict(_one(db.execute('SELECT * FROM evaluation_connections WHERE connection_id=?',
                                      (measurement['connection_id'],)), 'Original connection is missing'))
    system = dict(_one(db.execute('SELECT * FROM evaluation_systems WHERE system_id=?',
                                  (connection['system_id'],)), 'Original shared system is missing'))
    sender, = _one(db.execute('SELECT sender_id FROM evaluation_callback_stream_connections WHERE connection_id=?',
                              (connection['connection_id'],)), 'Original Callback stream is missing')
    binding = json.loads(connection['resolution_json'])
    creator, _, _ = _callback_creator(db, connection)
    start, end = json.loads(measurement['start_json']), json.loads(measurement['end_json'])
    require(measurement['status'] == 'completed' and measurement['closing_reason'] == 'procedure',
            'Shared measurement did not complete through its original Procedure close')
    require(start['system_time'] is None and end['system_time'] is None,
            'Procedure-close position cuts must retain their original absent clock')
    require(len(history) == 2 and [item['system_time'] for item in history] == ticks,
            'Score history does not match this measurement tick pair')
    require([item['record_id'] for item in history] == json.loads(measurement['record_ids_json']),
            'Score history differs from the measurement original record identities')
    sources = []
    for item in history:
        record = _one(db.execute('SELECT * FROM evaluation_message_records WHERE record_id=?', (item['record_id'],)),
                      'Original event record is missing')
        require(_record_view(db, record) == item and record['sender_id'] == sender
                and record['system_id'] == connection['system_id']
                and start['position'] < record['position'] <= end['position'],
                'Score event is not this connection original interval record')
        association = dict(_one(db.execute('''SELECT * FROM evaluation_callback_source_associations
            WHERE connection_id=? AND record_id=?''', (connection['connection_id'], item['record_id'])),
                                'Original Callback source association is missing'))
        raw, = _one(db.execute('SELECT raw_json FROM evaluation_callback_source_originals WHERE provider_id=? AND source_id=?',
                               (association['provider_id'], association['source_id'])),
                    'Original Callback source is missing')
        source = json.loads(raw)
        require(association['provider_id'] == binding['provider_id'] and association['position'] == item['position']
                and source['source_id'] == association['source_id'] and source['payload'] == item['payload']
                and source['system_time'] == item['system_time']
                and source['model_connection_id'] == creator['connection_id'],
                'Callback source differs from its original event')
        sources.append({'association': association, 'source': source})

    def scoped(method):
        return [_read_request(db, row[0]) for row in db.execute('''SELECT journal_id FROM evaluation_requests
            WHERE channel='adapter' AND method=? AND connection_id=? ORDER BY rowid''',
                                                               (method, connection['connection_id']))]

    advances = []
    for request in scoped('advance'):
        receipt = _validated_system_advance(db, request)
        require(receipt['binding'] == binding and receipt['coordinator_id'] == system['coordinator_id']
                and receipt['connection_id'] == connection['connection_id']
                and request['evaluation_run_id'] == measurement['evaluation_run_id']
                and request['params']['until'] == {'next_event': True}, 'Advance belongs to another shared scope')
        advances.append({'request': request, 'receipt': receipt})
    require(len(advances) == 2 and [item['receipt']['boundary']['system_time'] for item in advances] == ticks,
            'Expected exactly two authenticated advances for this connection')
    previous_position = start['position']
    for event, advance in zip(history, advances):
        boundary = advance['receipt']['boundary']
        require(previous_position < event['position'] <= boundary['position'] <= end['position']
                and start['wall_time'] <= boundary['wall_time'] <= end['wall_time'],
                'Event does not belong to its authenticated advance prefix')
        poll = _read_request(db, advance['receipt']['poll_journal_id'])
        require(event['record_id'] in poll['progress']['record_ingestion']['record_ids'],
                'Event was not committed by its original advance poll')
        previous_position = boundary['position']
    require(advances[-1]['receipt']['boundary']['position'] == end['position'],
            'Measurement end moved beyond the final authored advance')

    close_candidates = [request for request in scoped('poll')
                        if request['progress'].get('record_ingestion', {}).get('ingestion_boundary') == end]
    close_poll = _one(close_candidates, 'Original measurement close poll is missing or ambiguous')
    require(authenticated_poll_boundary(db, close_poll, binding=binding,
                coordinator_id=system['coordinator_id']) == end, 'Measurement end differs from authenticated close poll')
    reported = close_poll['terminal']['value']['boundary']
    require(reported['position'] == end['position'] and reported['system_time'] == ticks[-1]
            and close_poll['progress']['record_ingestion']['record_ids'] == []
            and advances[-1]['request']['terminal_at'] <= close_poll['accepted_at'],
            'Original close poll does not confirm the final tick after the final advance')
    assignment = dict(_one(db.execute('SELECT * FROM evaluation_control_assignments WHERE measurement_id=?',
                                      (measurement_id,)), 'Expected one original measurement control'))
    require(assignment['active'] == 0 and assignment['revision'] == 2 and assignment['pending_journal_id'] is None,
            'Original measurement control has not been fully revoked')
    revokes = [request for request in scoped('set_access') if request['params'].get('assignment_id') == assignment['assignment_id']
               and request['params'].get('active') is False]
    revoke = _one(revokes, 'Original control revoke is missing or ambiguous')
    _wire(revoke, binding)
    value = revoke['terminal']['value']
    require(revoke['terminal']['outcome'] == 'ok' and value['active'] is False and value['revision'] == 2
            and value['assignment_id'] == assignment['assignment_id'] and revoke['params']['expected_revision'] == 1
            and value['boundary'] == json.loads(assignment['confirmed_boundary_json'])
            and value['boundary']['position'] == end['position'] and value['boundary']['system_time'] is None
            and advances[-1]['request']['terminal_at'] <= revoke['accepted_at'] <= revoke['terminal_at'] <= close_poll['accepted_at'],
            'Control revoke is not the original confirmed transition before close poll')
    expected_control = {**value, 'confirmed': True, 'outcome': 'ok'}
    require(revoke['progress'].get('control_change') == expected_control,
            'Recorded control transition differs from original revoke wire result')
    return {'measurement_id': measurement_id, 'connection_id': connection['connection_id'],
            'start': start, 'end': end, 'sources': sources, 'advances': advances,
            'close_poll': close_poll, 'reported_close_boundary': reported,
            'control_assignment': assignment, 'revoke': revoke}
