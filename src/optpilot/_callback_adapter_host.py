"""Trusted callback provider bootstrap; stdout remains the public SDK protocol."""

import os
import socket
import threading

from ._batch_adapter_host_rpc import Peer
from ._callback_receipts import ACKNOWLEDGE_V2_CAPABILITY, ACKNOWLEDGE_V2_ENV
from .sdk.callback_adapter import CallbackAdapter
from .sdk.protocol import serve


def main(model):
    """Run the model supplied by the actual frozen Environment entrypoint."""
    descriptor = int(os.environ.pop("OPTPILOT_BATCH_PRIVATE_FD"))
    lock_descriptor = int(os.environ.pop("OPTPILOT_BATCH_LOCK_FD"))
    os.set_inheritable(descriptor, False)
    os.set_inheritable(lock_descriptor, False)
    service = None
    compact_ack = os.environ.pop(ACKNOWLEDGE_V2_ENV, None) == "1"

    def handle(method, params):
        if service is None:
            raise RuntimeError("Callback provider is not initialized.")
        if method == "metadata" and isinstance(params, str):
            return service.session_metadata(params)
        if method == "sources" and isinstance(params, dict) and set(params) == {"connection_id", "message_ids"}:
            return service.source_metadata(params["connection_id"], params["message_ids"])
        if method == "acknowledge":
            return service.acknowledge(params)
        if compact_ack and method == ACKNOWLEDGE_V2_CAPABILITY:
            return service.acknowledge_v2(params)
        if compact_ack and method == "acknowledgement_status":
            return service.acknowledgement_status(params)
        raise ValueError("Unsupported private callback host request.")

    peer = Peer(socket.socket(fileno=descriptor), handle)

    def lost_owner():
        peer.closed.wait()
        os._exit(71)

    threading.Thread(target=lost_owner, daemon=True, name="callback-owner-watch").start()
    bootstrap = peer.call("bootstrap", None)
    if getattr(model, "capture_source", None) is not None:
        from pathlib import Path
        model.capture_directory = Path(bootstrap["state_dir"]) / "traces"
    if bootstrap.pop("simcraft_decisions", False):
        from ._simcraft_callback import SimCraftCallback
        if not isinstance(model, SimCraftCallback):
            raise ValueError("Expected a SimCraft model")
        model.synchronous_decision = lambda request: peer.call("simcraft_decision", request)
    service = CallbackAdapter(**bootstrap, model=model)
    methods = {name: {key: value for key, value in method.contract().items() if key != "mode"}
               for name, method in service.methods.items()}
    announcement = {"provider_id": service.provider_id, "methods": methods}
    if compact_ack:
        announcement["capabilities"] = [ACKNOWLEDGE_V2_CAPABILITY]
    peer.call("ready", announcement)
    return serve(service.journal, service.methods)
