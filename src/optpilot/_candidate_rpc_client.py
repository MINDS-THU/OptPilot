"""Fixed, isolated root client for the guardian's private Unix socket."""

import socket
import struct
import sys


MAXIMUM = 4 * 1024 * 1024


def read_exact(connection, count):
    result = bytearray()
    while len(result) < count:
        chunk = connection.recv(count - len(result))
        if not chunk:
            raise OSError("Guardian response ended early.")
        result.extend(chunk)
    return bytes(result)


def main():
    value = sys.stdin.buffer.read(MAXIMUM + 1)
    if len(value) > MAXIMUM:
        return 2
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect("/control/channel.sock")
        connection.sendall(struct.pack("!I", len(value)) + value)
        size = struct.unpack("!I", read_exact(connection, 4))[0]
        if size > MAXIMUM:
            return 2
        sys.stdout.buffer.write(read_exact(connection, size))
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(3)  # Never leak host/configuration exceptions to the program.
