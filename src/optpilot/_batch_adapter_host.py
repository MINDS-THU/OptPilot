"""Actual trusted batch Adapter entry point; public stdio is SDK JSONL only."""

import os
import socket
import threading

from ._batch_adapter_host_rpc import Peer
from .sdk.batch_adapter import BatchAdapter
from .sdk.protocol import serve


class _Broker:
    def __init__(self, peer):
        self.peer = peer

    def submit(self, intent):
        return self.peer.call("broker.submit", intent)

    def inspect(self, intent):
        return self.peer.call("broker.inspect", intent)

    def cancel(self, intent, cancel_id):
        return self.peer.call("broker.cancel", {"intent": intent, "cancel_id": cancel_id})


def main():
    """Run only with the inherited host capability; no public bootstrap fields."""
    descriptor = int(os.environ.pop("OPTPILOT_BATCH_PRIVATE_FD"))
    lock_descriptor = int(os.environ.pop("OPTPILOT_BATCH_LOCK_FD"))
    os.set_inheritable(descriptor, False)
    os.set_inheritable(lock_descriptor, False)
    service = None

    def handle(method, params):
        if service is None:
            raise RuntimeError("Batch provider has not finished initialization.")
        if method == "metadata" and isinstance(params, str):
            return service.session_metadata(params)
        if method == "acknowledge":
            return service.acknowledge(params)
        raise ValueError("Unsupported private host request.")

    peer = Peer(socket.socket(fileno=descriptor), handle)
    # Losing the Core owner must not leave an old stdio provider alive holding
    # authority. Native executions are broker-owned and are never killed here.
    def lost_owner():
        peer.closed.wait()
        os._exit(71)

    threading.Thread(target=lost_owner, daemon=True, name="batch-owner-watch").start()
    options = peer.call("bootstrap", None)
    service = BatchAdapter(**options, broker=_Broker(peer))
    methods = {name: {key: value for key, value in method.contract().items() if key != "mode"}
               for name, method in service.methods.items()}
    peer.call("ready", {"provider_id": service.provider_id, "methods": methods})
    return serve(service.journal, service.methods)


if __name__ == "__main__":
    raise SystemExit(main())
