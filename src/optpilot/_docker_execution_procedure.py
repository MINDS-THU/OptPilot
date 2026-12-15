"""Private in-namespace channel for the guarded Procedure's standard streams.

Linux abstract Unix sockets are scoped to the job's private network namespace.
Only the root client may talk to PID 1. The authored nonroot process only has
its own stdin/stdout framing. No writable host mount or Engine endpoint.
"""

from collections import deque
import hashlib
import json
import socket
import struct
import sys


ADDRESS = "\0optpilot.procedure.v1"
MAX_LINE = 1024 * 1024
MAX_RPC = 8 * MAX_LINE
MAX_STREAM = 8 * MAX_LINE
MAX_FRAMES = 4096


def _peer(sock):
    return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))


def _receive(sock):
    def read(size):
        buf = bytearray()
        while len(buf) < size:
            data = sock.recv(min(size - len(buf), 65536))
            if not data:
                raise OSError("Incomplete private Procedure frame.")
            buf.extend(data)
        return bytes(buf)

    size = struct.unpack("!I", read(4))[0]
    if size > MAX_RPC:
        raise ValueError("Private Procedure message too large.")
    return read(size)


def _send(sock, data):
    if len(data) > MAX_RPC:
        raise ValueError("Private Procedure message too large.")
    sock.sendall(struct.pack("!I", len(data)) + data)


class Channel:
    """One PID 1 only. Resume by host-committed request index and reply ID."""

    def __init__(self):
        self.requests, self.fragments = [], bytearray()
        self.replies, self.pending = {}, deque()
        self.received = self.queued = self.delivered = 0
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.listener.bind(ADDRESS)
            self.listener.listen(8)
            self.listener.setblocking(False)
        except BaseException:
            self.listener.close()
            raise

    def close(self):
        self.listener.close()

    def receive_stdout(self, data):
        self.received += len(data)
        if self.received > MAX_STREAM:
            raise ValueError("Procedure stream exhausted.")
        self.fragments.extend(data)
        while b"\n" in self.fragments:
            line, _, self.fragments = self.fragments.partition(b"\n")
            if not line or len(line) >= MAX_LINE or len(self.requests) >= MAX_FRAMES:
                raise ValueError("Procedure output exceeds its frame limit.")
            self.requests.append(line.decode("utf-8"))
        if len(self.fragments) >= MAX_LINE:
            raise ValueError("Procedure output is not line bounded.")

    def _exchange(self, request):
        offset = request["after"]
        if type(offset) is not int or offset < 0 or offset > len(self.requests):
            raise ValueError("Unknown Procedure cursor.")
        reply = request["reply"]
        if reply is not None:
            number, frame = reply["sequence"], reply["frame"]
            if type(number) is not int or number <= 0 or type(frame) is not str or "\n" in frame:
                raise ValueError("Invalid Procedure delivery.")
            data = frame.encode("utf-8") + b"\n"
            digest = hashlib.sha256(data).digest()
            if number in self.replies:
                if self.replies[number] != digest:
                    raise ValueError("Reply identity changed.")
            else:
                if (number <= self.delivered or self.pending or len(data) > MAX_LINE
                        or self.queued + len(data) > MAX_STREAM or len(self.replies) >= MAX_FRAMES):
                    raise ValueError("Procedure reply exceeds channel bounds or arrived out of order.")
                self.replies[number] = digest
                self.queued += len(data)
                self.pending.append((number, data))
        return {"after": offset, "delivered": self.delivered,
                "frame": self.requests[offset] if offset < len(self.requests) else None}

    def serve(self):
        try:
            sock, _ = self.listener.accept()
        except BlockingIOError:
            return
        with sock:
            try:
                sock.settimeout(.25)
                if _peer(sock)[1] != 0:
                    return
                result = self._exchange(json.loads(_receive(sock)))
                _send(sock, json.dumps(result, ensure_ascii=False).encode())
            except (OSError, KeyError, ValueError, TypeError):
                # A lost acknowledgement never licenses another delivery.
                return


def _client():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(ADDRESS)
        if _peer(sock)[:2] != (1, 0):
            raise OSError("The private channel does not belong to PID 1.")
        _send(sock, sys.stdin.buffer.read(MAX_RPC + 1))
        sys.stdout.buffer.write(_receive(sock))


if __name__ == "__main__":
    try:
        _client()
    except Exception:
        sys.exit(3)
