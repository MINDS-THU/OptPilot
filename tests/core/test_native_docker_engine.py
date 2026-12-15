"""Exercise Docker Engine requests on an isolated local socket fixture."""

from collections import deque
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import socketserver
import stat
from threading import Lock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from optpilot import _native_docker_engine as transport
from optpilot._native_docker_engine import (
    DockerEngineAuthorityError, DockerEngineHTTPError, DockerEngineProtocolError,
    DockerEngineCreateNotDispatched, DockerEngineCreateUnconfirmed,
    DockerEngineStartNotDispatched, DockerEngineStartUnconfirmed,
    DockerEngineStopNotDispatched, DockerEngineStopUnconfirmed, NativeDockerEngine,
)


CONTAINER = "a" * 64
IMAGE = "sha256:" + "c" * 64
VERSION = {"Version": "29.1.2", "ApiVersion": "1.52", "MinAPIVersion": "1.44", "Os": "linux"}
INFO = {"ID": "fixture-daemon", "OSType": "linux", "ServerVersion": VERSION["Version"]}
CONTAINER_PATH = f"/v1.44/containers/{CONTAINER}/json"
START_PATH = f"/v1.44/containers/{CONTAINER}/start"
STOP_PATH = f"/v1.44/containers/{CONTAINER}/stop?t=0"
RELEASE_PATH = f"/v1.44/containers/{CONTAINER}/kill?signal=SIGUSR1"
CREATE_PATH = "/v1.44/containers/create?name=pinned-container"


def response(value, *, status="200 OK", headers=None):
    body = json.dumps(value).encode()
    return raw_response(body, status=status, headers=headers)


def raw_response(body, *, status="200 OK", headers=None):
    if headers is None:
        headers = [("Content-Length", str(len(body))), ("Content-Type", "application/json")]
    fields = "".join(f"{key}: {value}\r\n" for key, value in headers)
    return f"HTTP/1.1 {status}\r\n{fields}\r\n".encode() + body


class FixtureHandler(socketserver.StreamRequestHandler):
    def handle(self):
        with self.server.lock:
            self.server.connections += 1
            identity = self.server.connections
        while start := self.rfile.readline():
            length = 0
            for header in self.rfile:
                if header == b"\r\n":
                    break
                if header.lower().startswith(b"content-length:"):
                    length = int(header.partition(b":")[2])
            method, path, _ = start.decode().split()
            body = self.rfile.read(length)
            with self.server.lock:
                self.server.requests.append((identity, method, path))
                if body:
                    self.server.bodies.append(body)
                payload, close = self.server.actions[path].popleft() if self.server.actions.get(path) else (
                    self.server.defaults.get(path), False)
            if payload is not None:
                self.wfile.write(payload)
            if close or payload is None:
                return


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix Docker transport requires AF_UNIX")
class NativeDockerEngineTest(unittest.TestCase):
    @contextmanager
    def fixture(self):
        server = SimpleNamespace(connections=0, requests=[], actions={}, bodies=[], lock=Lock(), defaults={
            "/version": response(VERSION),
            "/info": response(INFO),
            CONTAINER_PATH: response({"Id": CONTAINER, "Name": "/pinned-container"}),
            START_PATH: raw_response(b"", status="204 No Content", headers=[]),
            CREATE_PATH: response({"Id": CONTAINER, "Warnings": []}, status="201 Created"),
            "/v1.44/containers/pinned-container/json": response({"Id": CONTAINER, "Name": "/pinned-container"}),
            f"/v1.44/images/{IMAGE}/json": response({"Id": IMAGE, "Os": "linux"}),
        })
        path = MagicMock(spec=Path)
        path.__str__.return_value = "/tmp/fixture-docker.sock"
        path.as_uri.return_value = "file:///tmp/fixture-docker.sock"
        path.resolve.return_value = path
        path.stat.return_value = SimpleNamespace(st_mode=stat.S_IFSOCK, st_dev=1, st_ino=1)
        server.path = path
        channels, threads = [], []

        def create_channel(family, kind):
            self.assertEqual((family, kind), (socket.AF_UNIX, socket.SOCK_STREAM))
            client, peer = socket.socketpair(family, kind)
            channels.extend((client, peer))

            def serve():
                with peer:
                    FixtureHandler(peer, str(path), server)

            def dial(name):
                self.assertEqual(name, str(path))
                thread = Thread(target=serve)
                threads.append(thread)
                thread.start()

            return SimpleNamespace(connect=dial, settimeout=client.settimeout, makefile=client.makefile,
                                   close=client.close, sendall=client.sendall)

        dialer = SimpleNamespace(AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM, socket=create_channel)
        with patch.object(transport, "Path", return_value=path) as endpoint_path, patch.object(transport, "socket", dialer):
            try:
                yield server, "unix://" + str(path)
                endpoint_path.assert_called_with(str(path))
            finally:
                for channel in channels:
                    channel.close()
                for thread in threads:
                    thread.join(timeout=2)
                    self.assertFalse(thread.is_alive())

    def engine(self, endpoint, **values):
        return NativeDockerEngine(endpoint, expected_daemon_id="fixture-daemon", timeout=1, **values)

    def test_create_sends_once_after_successful_authority_and_gate(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            gate = MagicMock(return_value=True)
            server.actions["/info"] = deque([(response({**INFO, "ID": "foreign-daemon"}), False)])
            configuration = {"Image": IMAGE, "HostConfig": {"NetworkMode": "none"}}
            with self.assertRaises(DockerEngineCreateNotDispatched):
                engine.create_container("pinned-container", configuration, before_dispatch=gate)
            gate.assert_not_called()
            self.assertEqual(engine.create_container("pinned-container", configuration, before_dispatch=gate),
                             (201, CONTAINER))
            gate.assert_called_once_with()
            self.assertEqual([path for _, method, path in server.requests if method == "POST"], [CREATE_PATH])
            self.assertEqual([json.loads(payload) for payload in server.bodies], [configuration])

    def test_deadline_stop_rechecks_ownership_on_same_authenticated_socket(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            server.defaults[STOP_PATH] = raw_response(b"", status="204 No Content", headers=[])
            check = MagicMock(return_value=True)
            self.assertEqual(engine._stop_verified(CONTAINER, authorize=check), 204)
            check.assert_called_once_with({"Id": CONTAINER, "Name": "/pinned-container"})
            self.assertEqual(server.connections, 1)
            self.assertEqual([(method, path) for _, method, path in server.requests],
                [("GET", "/version"), ("GET", "/info"), ("GET", CONTAINER_PATH), ("POST", STOP_PATH)])

    def test_guard_release_requires_fresh_ownership_and_never_retries_ambiguous_signal(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            self.assertIsNone(engine._release_verified(CONTAINER, authorize=lambda _: False))
            with self.assertRaises(ValueError):
                engine._release_verified("pinned-container", authorize=lambda _: True)
            server.actions[CONTAINER_PATH] = deque([(response({"Id": "b" * 64}), False)])
            with self.assertRaises(DockerEngineAuthorityError):
                engine._release_verified(CONTAINER, authorize=lambda _: True)
            with self.assertRaises(transport.DockerEngineReleaseUnconfirmed):
                engine._release_verified(CONTAINER, authorize=lambda _: True)
            self.assertEqual([path for _, method, path in server.requests if method == "POST"], [RELEASE_PATH])
            self.assertEqual(server.requests[-1][0], server.requests[-2][0])

    def test_deadline_stop_refuses_names_changed_ids_new_sockets_and_revoked_authority(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            for name in ("pinned-container", CONTAINER[:12], "X" * 64):
                with self.assertRaises(ValueError):
                    engine._stop_verified(name, authorize=lambda _: True)
            self.assertFalse(server.requests)
            server.actions[CONTAINER_PATH] = deque([(response({"Id": "b" * 64}), False)])
            with self.assertRaises(DockerEngineAuthorityError):
                engine._stop_verified(CONTAINER, authorize=lambda _: True)
            self.assertIsNone(engine._stop_verified(CONTAINER, authorize=lambda _: False))

            def moved(_):
                server.path.stat.return_value.st_ino += 1
                return True

            with self.assertRaises(DockerEngineAuthorityError):
                engine._stop_verified(CONTAINER, authorize=moved)
            self.assertNotIn("POST", [method for _, method, _ in server.requests])

    def test_deadline_stop_declines_closed_or_foreign_daemon_and_never_retries_lost_response(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            server.actions["/info"] = deque([(response({**INFO, "ID": "foreign-daemon"}), False)])
            with self.assertRaises(DockerEngineStopNotDispatched):
                engine._stop_verified(CONTAINER, authorize=lambda _: True)
            with self.assertRaises(DockerEngineStopUnconfirmed):
                engine._stop_verified(CONTAINER, authorize=lambda _: True)
            self.assertEqual([path for _, method, path in server.requests if method == "POST"], [STOP_PATH])

    def test_create_treats_disconnected_and_malformed_replies_as_uncertain(self):
        for reply in ((None, True), (response({"Id": "invalid"}, status="201 Created"), False)):
            with self.subTest(reply=reply), self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
                gate = MagicMock(return_value=True)
                server.actions[CREATE_PATH] = deque([reply])
                with self.assertRaises(DockerEngineCreateUnconfirmed):
                    engine.create_container("pinned-container", {"Image": IMAGE}, before_dispatch=gate)
                gate.assert_called_once_with()
                self.assertEqual([path for _, method, path in server.requests if method == "POST"], [CREATE_PATH])

    def test_start_reuses_the_verified_connection_after_inspection(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            at_gate = []

            def gate():
                at_gate.extend(server.requests)
                return True

            self.assertEqual(engine.start_container(CONTAINER, before_dispatch=gate), 204)
            self.assertEqual(at_gate, [(1, "GET", "/version"), (1, "GET", "/info"), (1, "GET", CONTAINER_PATH)])
            self.assertEqual(server.requests[len(at_gate):], [(1, "POST", START_PATH)])
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            self.assertEqual(server.requests[-1], (1, "GET", CONTAINER_PATH))
            with self.assertRaisesRegex(ValueError, "full ID"):
                engine.start_container("pinned-container", before_dispatch=gate)

    def test_start_checks_warm_socket_identity_before_the_gate(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            engine.identity()
            server.path.stat.return_value = SimpleNamespace(st_mode=stat.S_IFSOCK, st_dev=1, st_ino=2)
            gate = MagicMock(return_value=True)
            with self.assertRaises(DockerEngineStartNotDispatched):
                engine.start_container(CONTAINER, before_dispatch=gate)
            gate.assert_not_called()
            self.assertEqual(engine.start_container(CONTAINER, before_dispatch=gate), 204)
            gate.assert_called_once_with()
            self.assertEqual(server.requests, [
                (1, "GET", "/version"), (1, "GET", "/info"),
                (2, "GET", "/version"), (2, "GET", "/info"), (2, "POST", START_PATH),
            ])

    def test_start_auth_failure_leaves_gate_unused_and_later_call_can_send_once(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            server.actions["/info"] = deque([(response({**INFO, "ID": "foreign-daemon"}), False)])
            gate = MagicMock(return_value=True)
            with self.assertRaises(DockerEngineStartNotDispatched):
                engine.start_container(CONTAINER, before_dispatch=gate)
            gate.assert_not_called()
            self.assertEqual([method for _, method, _ in server.requests], ["GET", "GET"])
            self.assertEqual(engine.start_container(CONTAINER, before_dispatch=gate), 204)
            gate.assert_called_once_with()
            self.assertEqual([path for _, method, path in server.requests if method == "POST"], [START_PATH])

    def test_start_gate_refusal_never_dispatches_post(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            gate = MagicMock(return_value=False)
            self.assertIsNone(engine.start_container(CONTAINER, before_dispatch=gate))
            gate.assert_called_once_with()
            self.assertEqual(server.requests, [(1, "GET", "/version"), (1, "GET", "/info")])

    def test_start_after_dispatch_disconnect_is_ambiguous_and_has_no_transport_retry(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            server.actions[START_PATH] = deque([(None, True)])
            gate = MagicMock(return_value=True)
            with self.assertRaises(DockerEngineStartUnconfirmed):
                engine.start_container(CONTAINER, before_dispatch=gate)
            gate.assert_called_once_with()
            self.assertEqual(server.requests, [(1, "GET", "/version"), (1, "GET", "/info"), (1, "POST", START_PATH)])

    def test_reuses_socket_and_binds_linux_docker_version_before_inspecting(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            identity = engine.identity()
            self.assertEqual((identity.daemon_id, identity.server_version, identity.server_api_version, identity.api_version),
                             ("fixture-daemon", "29.1.2", "1.52", "1.44"))
            self.assertEqual(engine.inspect_container(CONTAINER)["Name"], "/pinned-container")
            self.assertEqual(engine.inspect_container("pinned-container")["Id"], CONTAINER)
            self.assertEqual(engine.inspect_image(IMAGE)["Os"], "linux")
            self.assertEqual(server.connections, 1)
            self.assertEqual(server.requests[:2], [(1, "GET", "/version"), (1, "GET", "/info")])
            self.assertTrue(all(method == "GET" for _, method, _ in server.requests))

    def test_expired_keep_alive_reconnects_and_reauthenticates_before_retry(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            server.actions[CONTAINER_PATH] = deque([(server.defaults[CONTAINER_PATH], True)])
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            self.assertEqual(server.requests, [
                (1, "GET", "/version"), (1, "GET", "/info"), (1, "GET", CONTAINER_PATH),
                (2, "GET", "/version"), (2, "GET", "/info"), (2, "GET", CONTAINER_PATH),
            ])

    def test_reconnect_rejects_changed_daemon_or_server_version(self):
        cases = [(VERSION, {**INFO, "ID": "other-daemon"}),
                 ({**VERSION, "Version": "29.1.3"}, {**INFO, "ServerVersion": "29.1.3"})]
        for version, info in cases:
            with self.subTest(version=version, info=info), self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
                engine.identity()
                engine.close()
                server.defaults.update({"/version": response(version), "/info": response(info)})
                with self.assertRaises(DockerEngineAuthorityError):
                    engine.inspect_container(CONTAINER)
                self.assertEqual([path for _, _, path in server.requests], ["/version", "/info", "/version", "/info"])

    def test_warm_connection_checks_configured_socket_before_reading(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            authenticated = engine.identity()
            server.path.stat.return_value = SimpleNamespace(st_mode=stat.S_IFSOCK, st_dev=1, st_ino=2)
            with self.assertRaisesRegex(DockerEngineAuthorityError, "listener changed"):
                engine.inspect_container(CONTAINER)
            self.assertEqual([path for _, _, path in server.requests], ["/version", "/info"])
            self.assertEqual(engine.identity(), authenticated)
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            self.assertEqual(server.requests, [
                (1, "GET", "/version"), (1, "GET", "/info"), (2, "GET", "/version"), (2, "GET", "/info"),
                (2, "GET", CONTAINER_PATH),
            ])
            server.path.resolve.return_value = Path("/tmp/different-docker.sock")
            with self.assertRaisesRegex(DockerEngineAuthorityError, "socket moved"):
                engine.identity()

    def test_rejects_foreign_platform_and_configured_version(self):
        with self.fixture() as (server, endpoint):
            with self.engine(endpoint, expected_server_version="29.1.1") as engine:
                with self.assertRaises(DockerEngineAuthorityError):
                    engine.identity()
            server.defaults["/info"] = response({**INFO, "OSType": "windows"})
            with self.engine(endpoint) as engine:
                with self.assertRaises(DockerEngineAuthorityError):
                    engine.identity()

    def test_malformed_or_truncated_body_fails_then_reconnects_on_next_read(self):
        http_json = [("Content-Type", "application/json")]
        chunks = http_json + [("Transfer-Encoding", "chunked")]
        good_chunk = b'49\r\n{"Id":"' + CONTAINER.encode() + b'"}\r\n'
        cases = [
            raw_response(b'{"Id":"one","Id":"two"}'),
            raw_response(b"[]"),
            raw_response(b"{", headers=http_json + [("Content-Length", "10")]),
            raw_response(b"4\r\n{}\r\n", headers=chunks),
            raw_response(good_chunk + b"0\r\n", headers=chunks),
            raw_response(b"", headers=http_json + [("Content-Length", "9000")]),
            raw_response(b"{}", headers=http_json + [("Content-Length", "2"), ("Content-Length", "2")]),
            response({"Id": "b" * 64}),
        ]
        for bad in cases:
            with self.subTest(bad=bad), self.fixture() as (server, endpoint), self.engine(endpoint, max_json_bytes=1024) as engine:
                server.actions[CONTAINER_PATH] = deque([(bad, True)])
                with self.assertRaises(DockerEngineProtocolError):
                    engine.inspect_container(CONTAINER)
                self.assertEqual(server.connections, 1)
                self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
                self.assertEqual(server.connections, 2)

    def test_accepts_complete_chunked_json_and_bounds_unannounced_size(self):
        with self.fixture() as (server, endpoint), self.engine(endpoint, max_json_bytes=1024) as engine:
            headers = [("Content-Type", "application/json"), ("Transfer-Encoding", "chunked")]
            body = json.dumps({"Id": CONTAINER}).encode()
            okay = raw_response(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n", headers=headers)
            big = raw_response(b"500\r\n" + b" " * 1280 + b"\r\n0\r\n\r\n", headers=headers)
            server.actions[CONTAINER_PATH] = deque([(okay, False), (big, False)])
            self.assertEqual(engine.inspect_container(CONTAINER)["Id"], CONTAINER)
            with self.assertRaisesRegex(DockerEngineProtocolError, "size limit"):
                engine.inspect_container(CONTAINER)

    def test_refuses_wrong_location_and_exposes_only_http_status(self):
        for endpoint in ("https://daemon.local", "tcp://127.0.0.1:2375", "unix://relative", "unix:////tmp/socket"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                self.engine(endpoint)
        with self.fixture() as (server, endpoint), self.engine(endpoint) as engine:
            with self.assertRaises(ValueError):
                engine.inspect_container("../version")
            with self.assertRaises(ValueError):
                engine.inspect_image("python:latest")
            self.assertEqual(server.requests, [])
            server.defaults[CONTAINER_PATH] = response({"message": "private details"}, status="404 Not Found")
            with self.assertRaises(DockerEngineHTTPError) as raised:
                engine.inspect_container(CONTAINER)
            self.assertEqual(raised.exception.status, 404)
            self.assertNotIn("private details", str(raised.exception))
