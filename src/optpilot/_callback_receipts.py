"""Canonical digest inputs for the private Callback acknowledgement exchange."""

from ._content_identity import request_digest


ACKNOWLEDGE_V2_CAPABILITY = "acknowledge_v2"
ACKNOWLEDGE_V2_ENV = "OPTPILOT_CALLBACK_PRIVATE_ACK_V2"
ACKNOWLEDGE_V2_MAX_BYTES = 2 * 1024 * 1024
ACKNOWLEDGE_V2_MAX_MESSAGES = 100


def initial_prefix_digest(*, binding_digest, coordinator_id, system_id, connection_id):
    return request_digest({
        "format": "optpilot.callback-acknowledgement-empty-prefix.v2",
        "binding_digest": binding_digest,
        "coordinator_id": coordinator_id,
        "system_id": system_id,
        "connection_id": connection_id,
    })


def next_prefix_digest(previous_digest, offset, item):
    return request_digest({
        "format": "optpilot.callback-acknowledgement-prefix-link.v2",
        "previous_digest": previous_digest,
        "offset": offset,
        "message": item,
    })
