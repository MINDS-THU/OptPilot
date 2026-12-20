"""Bounded duplex RPC over an inherited local socket, never public Adapter wire."""

from concurrent.futures import Future, ThreadPoolExecutor
import socket
import struct
import threading
from uuid import uuid4

from .sdk.protocol import decode_json, encode_json


MAX_FRAME = 8 * 1024 * 1024


class ChannelClosed(RuntimeError):
    """The original private request needs reconciliation after transport loss."""


class Peer:
    """The socket descriptor itself is the inherited private capability.

    This authenticates the launched local peer, not arbitrary same-user code.
    RPC identifiers are transient correlations; durable request/call identities
    remain in the SDK and broker journals. A timeout never retries an effect.
    """

    def __init__(self, sock, handler, *, workers=8, capacity=32):
        self.socket, self.handler = sock, handler
        self.socket.settimeout(1)
        self.closed = threading.Event()
        self._lock, self._write_lock = threading.Lock(), threading.Lock()
        self._pending = {}
        self._capacity = capacity
        self._incoming = threading.BoundedSemaphore(capacity)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="batch-private")
        self._thread = threading.Thread(target=self._read, daemon=True, name="batch-private-reader")
        self._thread.start()

    def _send(self, value):
        data = encode_json(value, max_bytes=MAX_FRAME)
        try:
            with self._write_lock:
                if self.closed.is_set():
                    raise ChannelClosed("Private channel is closed.")
                self.socket.sendall(struct.pack("!I", len(data)) + data)
        except OSError as error:
            self.close()
            raise ChannelClosed("Private channel write did not confirm delivery.") from error

    def call(self, method, params, *, timeout=30):
        identity, future = uuid4().hex, Future()
        with self._lock:
            if self.closed.is_set():
                raise ChannelClosed("Private channel is closed.")
            if len(self._pending) >= self._capacity:
                raise ValueError("Private channel has reached its in-flight limit.")
            self._pending[identity] = future
        try:
            self._send({"id": identity, "method": method, "params": params})
            return future.result(timeout=timeout)
        finally:
            with self._lock:
                self._pending.pop(identity, None)

    def _receive(self, length):
        data = bytearray()
        while len(data) < length:
            if self.closed.is_set():
                raise ChannelClosed("Private channel is closed.")
            try:
                chunk = self.socket.recv(min(length - len(data), 65536))
            except socket.timeout:
                continue
            if not chunk:
                raise ChannelClosed("Private peer exited.")
            data.extend(chunk)
        return bytes(data)

    def _read(self):
        try:
            while not self.closed.is_set():
                size = struct.unpack("!I", self._receive(4))[0]
                if not 1 <= size <= MAX_FRAME:
                    raise ValueError("Private frame exceeds its bound.")
                value = decode_json(self._receive(size), max_bytes=MAX_FRAME)
                if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
                    raise ValueError("Malformed private frame.")
                if set(value) == {"id", "method", "params"} and isinstance(value["method"], str):
                    if not self._incoming.acquire(blocking=False):
                        raise ValueError("Private peer exceeded its in-flight limit.")
                    self._pool.submit(self._invoke, value)
                elif set(value) == {"id", "ok", "value"} and type(value["ok"]) is bool:
                    with self._lock:
                        future = self._pending.get(value["id"])
                        if future is not None and not future.done():
                            if value["ok"]:
                                future.set_result(value["value"])
                            else:
                                future.set_exception(ChannelClosed("Private request failed: " + str(value["value"])[:512]))
                else:
                    raise ValueError("Malformed private request or reply.")
        except (OSError, ValueError, ChannelClosed, RuntimeError):
            pass
        finally:
            self.close()

    def _invoke(self, request):
        try:
            try:
                value = self.handler(request["method"], request["params"])
                encode_json(value, max_bytes=MAX_FRAME - 128)
                result = {"id": request["id"], "ok": True, "value": value}
            except Exception as error:
                # Do not forward internal broker diagnostics or credential values.
                result = {"id": request["id"], "ok": False, "value": type(error).__name__}
            self._send(result)
        except (OSError, ValueError, ChannelClosed):
            self.close()
        finally:
            self._incoming.release()

    def close(self):
        with self._lock:
            if self.closed.is_set():
                return
            self.closed.set()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ChannelClosed("Private peer is no longer available."))
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def join(self, timeout=5):
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)
