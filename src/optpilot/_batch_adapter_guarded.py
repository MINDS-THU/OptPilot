"""Declared Adapter ProgramRef for a single guarded Linux PID namespace.

An owner may reconnect to the same live service and SDK journals. Service
exit is final. No other container can adopt an ephemeral /work directory.
"""

import json
import os
import socket
import struct
import sys
import threading


def _listen(name):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind("\0optpilot.adapter.v1." + name)
        listener.listen(2)
        return listener
    except BaseException:
        listener.close()
        raise


def _accept(listener, token=None):
    while True:
        conn, _ = listener.accept()
        try:
            conn.settimeout(1)
            _, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if (uid, gid) == (0, 0):
                data = bytearray()
                while len(data) < 16:
                    part = conn.recv(16 - len(data))
                    if not part:
                        break
                    data.extend(part)
                if len(data) == 16 and (token is None or token == data):
                    conn.settimeout(None)
                    return conn, data
        except OSError:
            pass
        conn.close()


def _session(service, broker, public, private):
    from ._batch_adapter_host_rpc import Peer
    from .sdk.protocol import serve

    stop = threading.Event()
    def handle(method, params):
        if method == "metadata" and isinstance(params, str):
            return service.session_metadata(params)
        if method == "acknowledge":
            return service.acknowledge(params)
        if method == "finish" and params == {"provider_id": service.provider_id}:
            stop.set()
            return True
        raise ValueError("Unsupported private Adapter operation.")

    peer = Peer(private, handle)
    broker.peer = peer
    try:
        methods = {name: {key: value for key, value in method.contract().items() if key != "mode"}
                   for name, method in service.methods.items()}
        peer.call("ready", {"provider_id": service.provider_id, "methods": methods})
        with public.makefile("rb") as reader, public.makefile("wb") as writer:
            # A transport loss may leave committed requests. Reconciliation
            # runs through the very same SDK journal on the next connection.
            serve(service.journal, service.methods, stdin=reader, stdout=writer)
    except (OSError, RuntimeError, TimeoutError):
        pass
    finally:
        peer.close()
        peer.join()
        broker.peer = None
    return stop.is_set()


def main():
    # The dependency tree is a separate, content-addressed read-only grant.
    if os.getuid() != 65532 or os.getppid() != 1 or os.path.exists("/var/run/docker.sock"):
        raise OSError("The guarded Adapter needs the isolated worker.")
    sys.path.insert(0, "/optpilot/resources/0")
    from ._batch_adapter_host import _Broker
    from .sdk.batch_adapter import BatchAdapter

    options = json.loads(sys.stdin.buffer.readline(1024 * 1024 + 1))
    if options["state_dir"] != "/work/provider":
        raise ValueError("Adapter history must remain private to this job.")
    broker = _Broker(None)
    service = BatchAdapter(**options, broker=broker)
    with _listen("public") as public, _listen("private") as private:
        private.settimeout(10)
        while True:
            client, token = _accept(public)
            with client:
                try:
                    control, _ = _accept(private, token)
                except TimeoutError:
                    continue
                with control:
                    if _session(service, broker, client, control):
                        return 0


if __name__ == "__main__":
    raise SystemExit(main())
