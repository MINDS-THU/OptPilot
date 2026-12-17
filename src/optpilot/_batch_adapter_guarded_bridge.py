"""One isolated binary CLI relay. Run with Python -I -S in a private network.

Only stdlib code from the trusted controller enters this process. No package
from the mounted program or its dependency grant can be imported here.
"""

import os
import socket
import struct
import sys
import threading
import time


def connect(name, token):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + 10
    try:
        while True:
            try:
                sock.connect("\0optpilot.adapter.v1." + name)
                break
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.03)
        pid, uid, gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if pid <= 1 or (uid, gid) != (65532, 65532):
            raise OSError("Invalid provider identity.")
        with open("/proc/" + str(pid) + "/status", encoding="ascii") as stream:
            status = dict(line.split(":", 1) for line in stream if ":" in line)
        if int(status["PPid"]) != 1:
            raise OSError("Provider is not the original supervised program.")
        sock.sendall(bytes.fromhex(token))
        return sock
    except BaseException:
        sock.close()
        raise


def main():
    with connect(*sys.argv[1:]) as sock:
        def write():
            try:
                while data := os.read(0, 65536):
                    sock.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        threading.Thread(target=write, daemon=True).start()
        while data := sock.recv(65536):
            while data:
                data = data[os.write(1, data):]


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(3)
