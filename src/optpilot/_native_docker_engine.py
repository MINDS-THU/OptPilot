"""Bounded Docker Engine reads and gated requests on a fixed local Unix socket."""

from dataclasses import dataclass
import http.client
import math
from pathlib import Path
import re
import socket
import stat
from threading import Lock
from urllib.parse import urlencode

from .sdk.protocol import ProtocolError, decode_json, encode_json


_MAX_JSON_BYTES = 8 * 1024 * 1024
_MINIMUM_CLIENT_API = (1, 41)
_API_VERSION = re.compile(r"1\.([1-9][0-9]{0,2})")
_SERVER_VERSION = re.compile(r"[0-9][A-Za-z0-9.+_~-]{0,127}")
_DAEMON_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}")
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
_CHUNK_HEADER = re.compile(rb"([0-9a-fA-F]{1,16})(?:;[^\r\n]*)?\r\n")
_MAX_CHUNK_METADATA = 4096


class DockerEngineError(OSError):
    """The Engine did not provide a usable observation."""


class DockerEngineUnavailable(DockerEngineError):
    """The selected local socket or connection is unavailable."""


class DockerEngineAuthorityError(DockerEngineError):
    """The local daemon differs from the configured or previously verified identity."""


class DockerEngineProtocolError(DockerEngineError):
    """The Engine response was malformed, truncated, or outside configured bounds."""


class DockerEngineHTTPError(DockerEngineError):
    """The verified Engine returned an HTTP error status."""

    def __init__(self, status):
        self.status = status
        super().__init__(f"Docker Engine returned HTTP {status}.")


class DockerEngineStartNotDispatched(DockerEngineError):
    """Connection or authority verification failed before the start gate."""


class DockerEngineStartUnconfirmed(DockerEngineError):
    """The start request may have reached the daemon."""


class DockerEngineCreateNotDispatched(DockerEngineError):
    """Connection or authority verification failed before the create gate."""


class DockerEngineCreateUnconfirmed(DockerEngineError):
    """The create request may have reached the daemon."""


class DockerEngineStopNotDispatched(DockerEngineError):
    """The host guard could not authenticate a connection before stopping."""


class DockerEngineStopUnconfirmed(DockerEngineError):
    """A verified stop may have reached the daemon. Observe the original ID."""


class DockerEngineReleaseNotDispatched(DockerEngineError):
    """Authentication failed before releasing the waiting PID 1 guardian."""


class DockerEngineReleaseUnconfirmed(DockerEngineError):
    """The release may have arrived. Never signal or launch a second time."""


@dataclass(frozen=True)
class DockerEngineIdentity:
    endpoint: str
    daemon_id: str
    server_version: str
    server_api_version: str
    api_version: str


class _DisconnectedBeforeHeaders(DockerEngineUnavailable):
    """An idle connection was lost before a response could be read."""


def _socket_identity(path):
    value = path.stat()
    if not stat.S_ISSOCK(value.st_mode):
        raise DockerEngineAuthorityError("Docker endpoint must be a local Unix socket.")
    return value.st_dev, value.st_ino


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path
        self.auto_open = False
        self.socket_identity = None

    def connect(self):
        socket_identity = _socket_identity(self.path)
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            channel.settimeout(self.timeout)
            channel.connect(str(self.path))
            if _socket_identity(self.path) != socket_identity:
                raise DockerEngineAuthorityError("Docker socket changed during connection.")
        except BaseException:
            channel.close()
            raise
        self.sock = channel
        self.socket_identity = socket_identity


def _parsed_api(value):
    match = _API_VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise DockerEngineProtocolError("Docker Engine returned an invalid API version.")
    return 1, int(match[1])


def _read_chunked(stream, maximum):
    # http.client's bounded read accepts EOF in place of the final trailer
    # terminator. Require a complete frame before trusting a daemon response.
    body = bytearray()
    while True:
        line = stream.readline(_MAX_CHUNK_METADATA + 1)
        if not line.endswith(b"\r\n"):
            raise DockerEngineProtocolError("Docker Engine response has an incomplete chunk header.")
        match = _CHUNK_HEADER.fullmatch(line)
        if len(line) > _MAX_CHUNK_METADATA or match is None:
            raise DockerEngineProtocolError("Docker Engine response has an invalid chunk header.")
        size = int(match[1], 16)
        if size == 0:
            break
        if size > maximum - len(body):
            raise DockerEngineProtocolError("Docker Engine response exceeds the configured size limit.")
        data = stream.read(size)
        if len(data) != size or stream.read(2) != b"\r\n":
            raise DockerEngineProtocolError("Docker Engine response has an incomplete chunk.")
        body.extend(data)
    remaining = _MAX_CHUNK_METADATA
    while remaining:
        trailer = stream.readline(remaining + 1)
        if trailer == b"\r\n":
            return bytes(body)
        if not trailer.endswith(b"\r\n") or b":" not in trailer or len(trailer) > remaining:
            break
        remaining -= len(trailer)
    raise DockerEngineProtocolError("Docker Engine response has an invalid or incomplete chunk trailer.")


def _read_body(response, maximum):
    encodings = response.headers.get_all("Content-Encoding", [])
    lengths = response.headers.get_all("Content-Length", [])
    transfers = response.headers.get_all("Transfer-Encoding", [])
    if encodings and [value.lower().strip() for value in encodings] != ["identity"]:
        raise DockerEngineProtocolError("Docker Engine returned an unsupported content encoding.")
    if [value.lower().strip() for value in transfers] == ["chunked"] and not lengths:
        return _read_chunked(response.fp, maximum)
    if len(lengths) != 1 or transfers or not re.fullmatch(r"[0-9]{1,16}", lengths[0].strip()):
        raise DockerEngineProtocolError("Docker Engine returned invalid HTTP body framing.")
    length = int(lengths[0])
    if length > maximum:
        raise DockerEngineProtocolError("Docker Engine response exceeds the configured size limit.")
    try:
        body = response.read(length)
    except http.client.IncompleteRead:
        raise DockerEngineProtocolError("Docker Engine response was truncated.") from None
    if len(body) != length:
        raise DockerEngineProtocolError("Docker Engine response was truncated.")
    return body


class NativeDockerEngine:
    """Use a reviewed Linux daemon on one authenticated connection at a time.

    The socket timeout applies to individual I/O operations. An expired idle
    connection gets one fresh identity check and one read retry. A partial or
    invalid response discards the connection and is reported to the caller.
    """

    def __init__(self, endpoint, *, expected_daemon_id, expected_server_version=None,
                 timeout=5, max_json_bytes=_MAX_JSON_BYTES):
        if (not isinstance(endpoint, str) or not endpoint.startswith("unix:///")
                or endpoint.startswith("unix:////") or any(c in endpoint for c in ("\0", "\n", "\r"))):
            raise ValueError("Docker endpoint must be a fixed absolute unix:// path.")
        if not isinstance(expected_daemon_id, str) or _DAEMON_ID.fullmatch(expected_daemon_id) is None:
            raise ValueError("A reviewed Docker daemon ID is required.")
        if expected_server_version is not None and (
                not isinstance(expected_server_version, str) or _SERVER_VERSION.fullmatch(expected_server_version) is None):
            raise ValueError("Invalid reviewed Docker server version.")
        if type(timeout) not in (int, float) or not 0 < timeout <= 60 or not math.isfinite(timeout):
            raise ValueError("Docker socket timeout must be in (0, 60] seconds.")
        if type(max_json_bytes) is not int or not 1 <= max_json_bytes <= _MAX_JSON_BYTES:
            raise ValueError("Invalid Docker response size limit.")
        self._endpoint_path = Path(endpoint[len("unix://"):])
        try:
            self._path = self._endpoint_path.resolve(strict=True)
            _socket_identity(self._path)
        except DockerEngineError:
            raise
        except (OSError, RuntimeError):
            raise DockerEngineUnavailable("Docker endpoint could not be resolved.") from None
        self._expected_daemon_id = expected_daemon_id
        self._expected_server_version = expected_server_version
        self._timeout = timeout
        self._maximum = max_json_bytes
        self._lock = Lock()
        self._connection = None
        self._identity = None

    def _get(self, connection, path):
        try:
            connection.request("GET", path, headers={"Accept": "application/json"})
            response = connection.getresponse()
        except (http.client.RemoteDisconnected, http.client.NotConnected, BrokenPipeError,
                ConnectionResetError, ConnectionAbortedError):
            raise _DisconnectedBeforeHeaders("Docker keep-alive connection closed.") from None
        try:
            with response:
                body = _read_body(response, self._maximum)
                if response.status != http.client.OK:
                    raise DockerEngineHTTPError(response.status)
                content_types = response.headers.get_all("Content-Type", [])
                if len(content_types) != 1 or response.headers.get_content_type() != "application/json":
                    raise DockerEngineProtocolError("Docker Engine returned a non-JSON content type.")
                value = decode_json(body, max_bytes=self._maximum)
        except ProtocolError:
            raise DockerEngineProtocolError("Docker Engine returned invalid JSON.") from None
        if type(value) is not dict:
            raise DockerEngineProtocolError("Docker Engine returned a non-object JSON response.")
        return value

    def _verify_socket(self, connection=None):
        try:
            resolved = self._endpoint_path.resolve(strict=True)
            if resolved != self._path:
                raise DockerEngineAuthorityError("The configured Docker socket moved.")
            if connection is not None and _socket_identity(resolved) != connection.socket_identity:
                raise DockerEngineAuthorityError("The configured Docker listener changed on an open connection.")
        except DockerEngineAuthorityError:
            raise
        except (OSError, RuntimeError):
            raise DockerEngineAuthorityError("The configured Docker socket could not be verified.") from None

    def _connect(self):
        if not hasattr(socket, "AF_UNIX"):
            raise DockerEngineUnavailable("This platform does not support Unix Docker sockets.")
        self._verify_socket()
        connection = _UnixHTTPConnection(self._path, self._timeout)
        try:
            connection.connect()
            version = self._get(connection, "/version")
            minimum = _parsed_api(version.get("MinAPIVersion"))
            maximum = _parsed_api(version.get("ApiVersion"))
            selected = max(minimum, _MINIMUM_CLIENT_API)
            if maximum < selected:
                raise DockerEngineProtocolError("Docker Engine API does not support this reader.")
            server_version = version.get("Version")
            if not isinstance(server_version, str) or _SERVER_VERSION.fullmatch(server_version) is None:
                raise DockerEngineProtocolError("Docker Engine returned an invalid server version.")
            info = self._get(connection, "/info")
            if version.get("Os") != "linux" or info.get("OSType") != "linux":
                raise DockerEngineAuthorityError("A Linux Docker Engine is required.")
            if info.get("ID") != self._expected_daemon_id:
                raise DockerEngineAuthorityError("Docker daemon ID differs from the reviewed authority.")
            if (self._expected_server_version is not None and server_version != self._expected_server_version
                    or info.get("ServerVersion", server_version) != server_version):
                raise DockerEngineAuthorityError("Docker server version differs from the reviewed authority.")
            identity = DockerEngineIdentity(self._path.as_uri().replace("file:", "unix:", 1), info["ID"],
                                            server_version, version["ApiVersion"], f"1.{selected[1]}")
            if self._identity is not None and self._identity != identity:
                raise DockerEngineAuthorityError("Docker Engine identity changed after reconnect.")
            self._verify_socket(connection)
            self._identity = identity
            self._connection = connection
        except BaseException:
            connection.close()
            raise

    def _close_connection(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _request(self, path=None, *, validate=None):
        with self._lock:
            for attempt in range(2):
                if self._connection is not None and self._connection.sock is None:
                    self._close_connection()
                reused = self._connection is not None
                try:
                    if not reused:
                        self._connect()
                    else:
                        self._verify_socket(self._connection)
                    if path is None:
                        return self._identity
                    value = self._get(self._connection, f"/v{self._identity.api_version}{path}")
                    self._verify_socket(self._connection)
                    if validate is not None:
                        validate(value)
                    return value
                except _DisconnectedBeforeHeaders:
                    self._close_connection()
                    if attempt or not reused:
                        raise
                except DockerEngineError:
                    self._close_connection()
                    raise
                except http.client.HTTPException:
                    self._close_connection()
                    raise DockerEngineProtocolError("Docker Engine returned a malformed HTTP response.") from None
                except (OSError, RuntimeError):
                    self._close_connection()
                    raise DockerEngineUnavailable("The selected Docker connection is unavailable.") from None

    def identity(self):
        return self._request()

    def inspect_container(self, container):
        if not isinstance(container, str) or _CONTAINER_NAME.fullmatch(container) is None:
            raise ValueError("Use a full Docker container ID or a fixed local container name.")

        def validate(value):
            identity = value.get("Id")
            matches = identity == container if _CONTAINER_ID.fullmatch(container) else value.get("Name") == "/" + container
            if not matches or not isinstance(identity, str) or _CONTAINER_ID.fullmatch(identity) is None:
                raise DockerEngineProtocolError("Container inspection identity differs from the requested container.")

        return self._request(f"/containers/{container}/json", validate=validate)

    def inspect_image(self, image_id):
        if not isinstance(image_id, str) or _IMAGE_ID.fullmatch(image_id) is None:
            raise ValueError("Use the fixed Docker image ID.")
        def validate(value):
            if value.get("Id") != image_id:
                raise DockerEngineProtocolError("Image inspection identity differs from the requested image.")

        return self._request(f"/images/{image_id}/json", validate=validate)

    def start_container(self, container, *, before_dispatch):
        """Send one gated start on the verified connection to the fixed daemon."""
        if not isinstance(container, str) or _CONTAINER_ID.fullmatch(container) is None:
            raise ValueError("Starting a Docker container requires its full ID.")
        return self._gated_post(
            f"/containers/{container}/start", before_dispatch=before_dispatch, operation="start",
            not_dispatched=DockerEngineStartNotDispatched, unconfirmed=DockerEngineStartUnconfirmed,
        )

    def _stop_verified(self, container, *, authorize):
        return self._verified_action(container, authorize=authorize, release=False)

    def _release_verified(self, container, *, authorize):
        return self._verified_action(container, authorize=authorize, release=True)

    def _verified_action(self, container, *, authorize, release):
        """Observe and signal the fixed PID 1 on one authenticated socket."""
        if not isinstance(container, str) or _CONTAINER_ID.fullmatch(container) is None:
            raise ValueError("Host guard actions require a full Docker container ID.")
        not_dispatched = DockerEngineReleaseNotDispatched if release else DockerEngineStopNotDispatched
        unconfirmed = DockerEngineReleaseUnconfirmed if release else DockerEngineStopUnconfirmed
        suffix = "kill?signal=SIGUSR1" if release else "stop?t=0"

        def gate():
            # _gated_post holds this reader's lock and authenticated the peer.
            connection = self._connection
            target = self._get(connection, f"/v{self._identity.api_version}/containers/{container}/json")
            if target.get("Id") != container:
                raise DockerEngineAuthorityError("Host guard target differs from the authorized ID.")
            if not authorize(target):
                return False
            self._verify_socket(connection)
            if connection.sock is None:
                raise not_dispatched("Docker disconnected before dispatch.")
            return True

        return self._gated_post(
            f"/containers/{container}/{suffix}", before_dispatch=gate,
            operation="release" if release else "stop", not_dispatched=not_dispatched, unconfirmed=unconfirmed,
        )

    def create_container(self, name, configuration, *, before_dispatch):
        """Send one gated create for the fixed name and return the verified response."""
        if not isinstance(name, str) or _CONTAINER_NAME.fullmatch(name) is None:
            raise ValueError("Creating a Docker container requires a fixed local name.")
        if type(configuration) is not dict:
            raise ValueError("A Docker container configuration is required.")
        body = encode_json(configuration, max_bytes=self._maximum)
        return self._gated_post(
            "/containers/create?" + urlencode({"name": name}), before_dispatch=before_dispatch, operation="create",
            not_dispatched=DockerEngineCreateNotDispatched, unconfirmed=DockerEngineCreateUnconfirmed,
            body=body,
        )

    def _gated_post(self, path, *, before_dispatch, operation, not_dispatched, unconfirmed, body=None):
        with self._lock:
            reuse = False
            try:
                try:
                    if self._connection is None or self._connection.sock is None:
                        self._close_connection()
                        self._connect()
                    connection = self._connection
                    if connection.sock is None:
                        raise DockerEngineUnavailable("Docker connection closed during authentication.")
                    self._verify_socket(connection)
                except (OSError, RuntimeError, http.client.HTTPException):
                    raise not_dispatched(f"Docker {operation} connection could not be authenticated before dispatch.") from None
                # The caller commits the original intent under its submission
                # lock before request() can hand any bytes to the socket.
                if not before_dispatch():
                    reuse = True
                    return None
                path = f"/v{self._identity.api_version}{path}"
                headers = {"Content-Length": "0"} if body is None else {"Content-Type": "application/json"}
                try:
                    connection.request("POST", path, body=body, headers=headers)
                    with connection.getresponse() as response:
                        if not 200 <= response.status <= 599:
                            raise DockerEngineProtocolError("Docker Engine returned an invalid response status.")
                        if body is not None:
                            container_id = self._created_id(response)
                            self._verify_socket(connection)
                            reuse = response.status == http.client.CREATED
                            return response.status, container_id
                        self._verify_socket(connection)
                        reuse = response.status == http.client.NO_CONTENT
                        return response.status
                except (OSError, RuntimeError, http.client.HTTPException, ProtocolError):
                    raise unconfirmed(f"Docker {operation} response is unconfirmed.") from None
            finally:
                if not reuse:
                    self._close_connection()

    def _created_id(self, response):
        content = _read_body(response, self._maximum)
        if response.status != http.client.CREATED:
            return None
        content_types = response.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or response.headers.get_content_type() != "application/json":
            raise DockerEngineProtocolError("Docker Engine returned a non-JSON create response.")
        value = decode_json(content, max_bytes=self._maximum)
        identity = value.get("Id") if type(value) is dict else None
        if not isinstance(identity, str) or _CONTAINER_ID.fullmatch(identity) is None:
            raise DockerEngineProtocolError("Docker Engine returned an invalid created container ID.")
        return identity

    def close(self):
        with self._lock:
            self._close_connection()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
