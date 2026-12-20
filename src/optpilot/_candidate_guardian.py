"""Standalone root guardian for one isolated, persistent Candidate process.

Only the nonroot child executes author source. The root-only Unix socket and
SQLite spool are private to this PID namespace. Controller reconnects do not
replace the child. This guardian remains alive after actual child termination
so durable messages and wait diagnostics can be acquired before disposal.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).parent))
from _docker_execution_watchdog import arm, retain_evidence  # noqa: E402
from _candidate_artifact_capture import (  # noqa: E402
    MAX_SNAPSHOTS, MAX_SPOOL_BYTES, decode_snapshot, stage_artifact, workspace_parts,
)
from candidate_protocol import decode_json, encode_json, program_wire, validate_generator_wire, validate_program_transport  # noqa: E402


CONTROL = Path("/control")
RPC_MAX = 4 * 1024 * 1024
CHILD_UID = 65532


def drop_identity(deadline):
    os.setgroups([])
    os.setgid(CHILD_UID)
    os.setuid(CHILD_UID)
    if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
        raise OSError("Cannot enforce no-new-privileges.")
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    if os.getuid() != CHILD_UID or os.getgid() != CHILD_UID or os.getgroups() or fields["NoNewPrivs"].strip() != "1":
        raise OSError("Child identity was not established.")
    if any(int(fields[key].strip(), 16) for key in ("CapInh", "CapPrm", "CapEff", "CapAmb")):
        raise OSError("Child retained usable capabilities.")
    if time.monotonic() >= deadline:
        raise OSError("Program launch exceeded its time window.")


def sandbox_processes():
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
            if all(int(value) == CHILD_UID for value in fields["Uid"].split()):
                result.append(int(entry.name))
        except (OSError, KeyError, ValueError):
            continue
    return result


def kill_sandbox_processes():
    """Signal pidfd-owned nonroot processes, excluding root guardian/RPC clients."""
    for pid in sandbox_processes():
        descriptor = None
        try:
            descriptor = os.pidfd_open(pid)
            # pidfd pins the signal target. Recheck current identity after open;
            # a reused PID cannot turn this into a signal to a root RPC process.
            fields = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
            if all(int(value) == CHILD_UID for value in fields["Uid"].split()):
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        except (ProcessLookupError, FileNotFoundError):
            pass
        finally:
            if descriptor is not None:
                os.close(descriptor)


class Spool:
    def __init__(self, config):
        self.config = config
        self.wire = program_wire(config["start"])
        self.path = CONTROL / "messages.sqlite3"
        self.artifact_lock = threading.Lock()
        with self.database() as db:
            db.execute("CREATE TABLE state(singleton INTEGER PRIMARY KEY,value BLOB NOT NULL)")
            db.execute("""CREATE TABLE messages(direction TEXT NOT NULL,message_id TEXT NOT NULL,sequence INTEGER NOT NULL,
                frame BLOB NOT NULL,phase TEXT NOT NULL,offset INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(direction,message_id),UNIQUE(direction,sequence))""")
            db.execute("""CREATE TABLE deliveries(delivery_id TEXT PRIMARY KEY,replay_id TEXT UNIQUE,
                message_id TEXT NOT NULL,sequence INTEGER NOT NULL,phase TEXT NOT NULL,
                offset INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX delivery_by_message ON deliveries(message_id)")
            db.execute("CREATE INDEX queued_deliveries ON deliveries(phase) WHERE phase='queued'")
            db.execute("""CREATE TABLE channel_usage(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                frame_count INTEGER NOT NULL CHECK(frame_count>=0),
                frame_bytes INTEGER NOT NULL CHECK(frame_bytes>=0))""")
            db.execute("INSERT INTO channel_usage VALUES(1,0,0)")
            db.execute("""CREATE TRIGGER count_message AFTER INSERT ON messages BEGIN
                UPDATE channel_usage SET frame_count=frame_count+1,frame_bytes=frame_bytes+length(NEW.frame)
                WHERE singleton=1;
                END""")
            db.execute("""CREATE TRIGGER count_replay AFTER INSERT ON deliveries WHEN NEW.replay_id IS NOT NULL BEGIN
                UPDATE channel_usage SET frame_count=frame_count+1,frame_bytes=frame_bytes+(
                    SELECT length(frame) FROM messages WHERE direction='outbound' AND message_id=NEW.message_id)
                WHERE singleton=1;
                END""")
            db.execute("CREATE TABLE errors(sequence INTEGER PRIMARY KEY,value BLOB NOT NULL)")
            db.execute("""CREATE TABLE artifacts(request_id TEXT PRIMARY KEY,journal_id TEXT UNIQUE NOT NULL,
                value BLOB NOT NULL)""")
            initial = {"status": "accepted", "uncertainty": False, "cancel_requested": False, "started_at": None,
                       "ended_at": None, "result": None, "child_pid": None, "sandbox_empty": False}
            db.execute("INSERT INTO state VALUES(1,?)", (encode_json(initial),))
        self.path.chmod(0o600)
        self.put("outbound", config["start"])

    @contextmanager
    def database(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def state(self, **changes):
        with self.database() as db:
            value = decode_json(db.execute("SELECT value FROM state").fetchone()[0], max_bytes=RPC_MAX)
            if changes:
                value.update(changes)
                db.execute("UPDATE state SET value=?", (encode_json(value, max_bytes=RPC_MAX),))
            return value

    def _frame(self, direction, value):
        value = validate_program_transport(value, direction=direction, wire=self.wire, max_bytes=self.config["max_line_bytes"])
        if direction == "outbound" and value["payload"].get("type") == "program_started" and value != self.config["start"]:
            raise ValueError("Program startup identity is fixed.")
        frame = encode_json(value, max_bytes=self.config["max_line_bytes"])
        if len(frame) + 1 > self.config["max_line_bytes"]:
            raise ValueError("Frame exceeds bound.")
        return value, frame

    def _capacity(self, db, frame):
        # Each replay consumes one bounded journal entry and its frame budget,
        # even though the immutable frame bytes are shared with the original.
        count, size = db.execute("SELECT frame_count,frame_bytes FROM channel_usage WHERE singleton=1").fetchone()
        if count >= self.config["max_messages"] or size + len(frame) > self.config["max_journal_bytes"]:
            raise ValueError("Channel capacity exceeded.")

    @staticmethod
    def _live(db):
        state = decode_json(db.execute("SELECT value FROM state").fetchone()[0], max_bytes=RPC_MAX)
        if state["ended_at"] is not None:
            raise ValueError("Candidate has already ended.")

    def _admit(self, db, direction, value, frame):
        old = db.execute("SELECT * FROM messages WHERE direction=? AND message_id=?", (direction, value["message_id"])).fetchone()
        if old:
            if old["frame"] != frame:
                raise ValueError("Message identity conflict.")
            return
        if direction == "inbound":
            last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM messages WHERE direction='inbound'").fetchone()[0]
            if value["sequence"] != last + 1:
                raise ValueError("New Candidate output sequence must advance by one.")
        else:
            self._live(db)
            if self.wire == "generator" and value["sequence"] != 1:
                request = db.execute("""SELECT 1 FROM messages WHERE direction='inbound'
                    AND json_extract(CAST(frame AS TEXT),'$.payload.id')=? LIMIT 1""", (value["payload"]["id"],)).fetchone()
                if request is None:
                    raise ValueError("Generator reply has no request on this execution.")
        self._capacity(db, frame)
        db.execute("INSERT INTO messages(direction,message_id,sequence,frame,phase) VALUES(?,?,?,?,?)",
                   (direction, value["message_id"], value["sequence"], frame, "queued" if direction == "outbound" else "received"))

    def put(self, direction, value):
        value, frame = self._frame(direction, value)
        with self.database() as db:
            self._admit(db, direction, value, frame)
            if direction == "inbound":
                phase = "received"
            else:
                old = db.execute("SELECT phase FROM deliveries WHERE message_id=? ORDER BY rowid LIMIT 1", (value["message_id"],)).fetchone()
                phase = old[0] if old else "queued"
                if old is None:
                    self._live(db)
                    db.execute("INSERT INTO deliveries(delivery_id,message_id,sequence,phase) VALUES(?,?,?,?)",
                               (encode_json(["original", value["message_id"]]).decode(), value["message_id"], value["sequence"], phase))
            return {"message_id": value["message_id"], "sequence": value["sequence"], "phase": phase}

    def receive_stdout(self, frame):
        maximum = self.config["max_line_bytes"]
        value = decode_json(frame, max_bytes=maximum)
        if self.wire == "candidate":
            self.put("inbound", value)
        else:
            request = validate_generator_wire(value, kind="request", max_bytes=maximum)
            with self.database() as db:
                last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM messages WHERE direction='inbound'").fetchone()[0]
                sequence = last + 1
                value, frame = self._frame("inbound", {"message_id": f"generator-request:{sequence}",
                                                       "sequence": sequence, "payload": request})
                self._admit(db, "inbound", value, frame)

    def stdin_line(self, frame):
        if self.wire == "generator":
            maximum = self.config["max_line_bytes"]
            frame = encode_json(decode_json(frame, max_bytes=maximum)["payload"], max_bytes=maximum)
        return frame + b"\n"

    def replay(self, replay_id, value):
        if type(replay_id) is not str or not replay_id or len(replay_id.encode("utf-8")) > 512:
            raise ValueError("Invalid private replay identity.")
        value, frame = self._frame("outbound", value)
        with self.database() as db:
            self._admit(db, "outbound", value, frame)
            old = db.execute("SELECT * FROM deliveries WHERE replay_id=?", (replay_id,)).fetchone()
            if old:
                if old["message_id"] != value["message_id"] or old["sequence"] != value["sequence"]:
                    raise ValueError("Replay identity conflict.")
                phase = old["phase"]
            else:
                self._live(db)
                self._capacity(db, frame)
                phase = "queued"
                db.execute("INSERT INTO deliveries(delivery_id,replay_id,message_id,sequence,phase) VALUES(?,?,?,?,?)",
                           (encode_json(["replay", replay_id]).decode(), replay_id, value["message_id"], value["sequence"], phase))
            return {"replay_id": replay_id, "message_id": value["message_id"], "sequence": value["sequence"], "phase": phase}

    @staticmethod
    def _poll_bounds(after, limit):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid poll bounds.")

    def _poll(self, db, after, limit):
        rows = db.execute("SELECT frame FROM messages WHERE direction='inbound' AND sequence>? ORDER BY sequence LIMIT ?",
                          (after, limit))
        values, size = [], 0
        for row in rows:
            if size + len(row[0]) > RPC_MAX // 2:
                break
            values.append(decode_json(row[0], max_bytes=self.config["max_line_bytes"]))
            size += len(row[0])
        return values

    def poll(self, after, limit):
        self._poll_bounds(after, limit)
        with self.database() as db:
            return self._poll(db, after, limit)

    def inspect_poll(self, after, limit):
        """One observation of a live channel; terminal output uses the normal drain."""
        self._poll_bounds(after, limit)
        with self.database() as db:
            state = decode_json(db.execute("SELECT value FROM state").fetchone()[0], max_bytes=RPC_MAX)
            live = state["status"] == "running" and state["uncertainty"] is False
            return {"state": state, "page": self._poll(db, after, limit) if live else None}

    def save_artifact(self, request_id, journal_id, path):
        with self.artifact_lock:
            with self.database() as db:
                old = self._artifact_request(db, request_id, journal_id, "save_artifact", {"path": path})
                if old is not None:
                    return old
                state = decode_json(db.execute("SELECT value FROM state").fetchone()[0], max_bytes=RPC_MAX)
                if state["ended_at"] is not None or state["cancel_requested"]:
                    return {"error": "artifact_unavailable"}
                count, used = db.execute("SELECT COUNT(*),COALESCE(SUM(length(value)),0) FROM artifacts").fetchone()
                if count >= MAX_SNAPSHOTS:
                    return {"error": "artifact_limit"}
            result = self._capture_workspace(path)
            encoded = encode_json(result, max_bytes=RPC_MAX)
            if used + len(encoded) > MAX_SPOOL_BYTES:
                # Preserve a stable refusal without filling the guardian's spool.
                result = {"error": "artifact_limit"}
                encoded = encode_json(result)
            with self.database() as db:
                db.execute("INSERT INTO artifacts VALUES(?,?,?)", (request_id, journal_id, encoded))
            return result

    def _artifact_request(self, db, request_id, journal_id, method, params):
        if self.wire != "generator" or type(request_id) is not str or type(journal_id) is not str:
            raise ValueError("Invalid Generator artifact identity.")
        if not journal_id or len(journal_id.encode("utf-8")) > 512:
            raise ValueError("Invalid Generator artifact journal identity.")
        original = db.execute("""SELECT frame FROM messages WHERE direction='inbound'
            AND json_extract(CAST(frame AS TEXT),'$.payload.id')=? ORDER BY sequence LIMIT 1""", (request_id,)).fetchone()
        if original is None or decode_json(original["frame"], max_bytes=self.config["max_line_bytes"])["payload"] != {
            "id": request_id, "method": method, "params": params,
        }:
            raise ValueError("Artifact has no matching original Generator request.")
        old = db.execute("SELECT * FROM artifacts WHERE request_id=? OR journal_id=?", (request_id, journal_id)).fetchone()
        if old is None:
            return None
        if old["request_id"] != request_id or old["journal_id"] != journal_id:
            raise ValueError("Original artifact request is bound to a different service journal.")
        return decode_json(old["value"], max_bytes=RPC_MAX)

    def read_artifact(self, request_id, journal_id, ref, snapshot):
        with self.artifact_lock:
            with self.database() as db:
                old = self._artifact_request(db, request_id, journal_id, "read_artifact", {"ref": ref})
                state = decode_json(db.execute("SELECT value FROM state").fetchone()[0], max_bytes=RPC_MAX)
                if state["ended_at"] is not None or state["cancel_requested"]:
                    return {"error": "artifact_unavailable"}
                if old is not None:
                    return old
                if db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] >= MAX_SNAPSHOTS:
                    return {"error": "artifact_limit"}
            result = stage_artifact(ref, snapshot)
            with self.database() as db:
                db.execute("INSERT INTO artifacts VALUES(?,?,?)", (request_id, journal_id, encode_json(result)))
            return result

    @staticmethod
    def _capture_workspace(path):
        try:
            workspace_parts(path)
        except ValueError:
            return {"error": "artifact_unavailable"}
        # Popen applies the fixed identity without a Python preexec callback in
        # this threaded process. No environment or control descriptors are inherited.
        captured = subprocess.run([sys.executable, "-I", "-B", "/optpilot/runtime/_candidate_artifact_capture.py", path],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3,
            cwd="/optpilot/runtime", env={"LANG": "C.UTF-8"}, user=CHILD_UID, group=CHILD_UID, extra_groups=[], close_fds=True)
        if captured.returncode == 3:
            return {"error": "artifact_unavailable"}
        if captured.returncode != 0:
            raise OSError("Original workspace capture is unavailable.")
        snapshot = decode_json(captured.stdout, max_bytes=RPC_MAX)
        decode_snapshot(snapshot)
        return {"snapshot": snapshot}

    def error(self, code, raw=b""):
        with self.database() as db:
            db.execute("INSERT INTO errors(value) VALUES(?)", (encode_json({"code": code, "raw_prefix_base64": base64.b64encode(raw[:8192]).decode()}),))


def receive(sock, count):
    value = bytearray()
    while len(value) < count:
        chunk = sock.recv(count - len(value))
        if not chunk:
            raise OSError("Private RPC ended early.")
        value.extend(chunk)
    return bytes(value)


def serve(spool, ready):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(CONTROL / "channel.sock"))
    os.chmod(CONTROL / "channel.sock", 0o600)
    listener.listen(8)
    capacity = threading.BoundedSemaphore(8)
    pool = ThreadPoolExecutor(max_workers=4)
    ready.set()

    def handle(client):
        try:
            client.settimeout(5)
            size = struct.unpack("!I", receive(client, 4))[0]
            if size > RPC_MAX:
                raise ValueError("Private RPC frame exceeds bound.")
            request = decode_json(receive(client, size), max_bytes=RPC_MAX)
            if type(request) is not dict or set(request) != {"method", "params"}:
                raise ValueError("Malformed private RPC.")
            method, params = request["method"], request["params"]
            if method == "inspect" and params is None:
                result = spool.state()
            elif method == "poll" and type(params) is dict and set(params) == {"after_sequence", "limit"}:
                result = spool.poll(params["after_sequence"], params["limit"])
            elif method == "inspect_poll" and type(params) is dict and set(params) == {"after_sequence", "limit"}:
                result = spool.inspect_poll(params["after_sequence"], params["limit"])
            elif method == "deliver":
                result = spool.put("outbound", params)
            elif method == "replay" and type(params) is dict and set(params) == {"replay_id", "envelope"}:
                result = spool.replay(params["replay_id"], params["envelope"])
            elif method == "save_artifact" and type(params) is dict and set(params) == {"request_id", "journal_id", "path"}:
                result = spool.save_artifact(**params)
            elif method == "read_artifact" and type(params) is dict and set(params) == {"request_id", "journal_id", "ref", "snapshot"}:
                result = spool.read_artifact(**params)
            elif method == "cancel" and params is None:
                state = spool.state()
                accepted = state["ended_at"] is None
                if accepted:
                    spool.state(cancel_requested=True)
                result = {"accepted": accepted}
            else:
                raise ValueError("Unsupported private RPC.")
            output = {"ok": True, "value": result}
        except Exception:
            output = {"ok": False, "error": "invalid_or_unavailable"}
        try:
            data = encode_json(output, max_bytes=RPC_MAX)
            client.sendall(struct.pack("!I", len(data)) + data)
        except (OSError, ValueError):
            pass
        finally:
            client.close()
            capacity.release()

    while True:
        client, _ = listener.accept()
        if capacity.acquire(blocking=False):
            pool.submit(handle, client)
        else:
            client.close()


def main():
    if os.getuid() != 0 or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return 2
    config = decode_json(Path("/optpilot/runtime/request.json").read_bytes(), max_bytes=RPC_MAX)
    CONTROL.mkdir(mode=0o700, exist_ok=True)
    CONTROL.chmod(0o700)
    spool = Spool(config)
    ready = threading.Event()
    serving = False
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(True))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(True))
    child = deadline = None
    result = {"exit_code": None, "stderr": "", "stderr_bytes": 0, "stderr_truncated": False,
              "protocol_error": None, "cancelled": False}
    captured, incoming = bytearray(), bytearray()
    selector = selectors.DefaultSelector()
    try:
        environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/work", "TMPDIR": "/work", "LANG": "C.UTF-8",
                       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "OPTPILOT_CANDIDATE_SDK": config["sdk_path"],
                       "OPTPILOT_RESOURCES": json.dumps(config["resources"], separators=(",", ":"))}
        deadline, _ = arm(config, cleanup_seconds=8.0)
        child = subprocess.Popen(config["command"], cwd="/optpilot/source", env=environment, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
                                 start_new_session=True, preexec_fn=lambda: drop_identity(deadline), bufsize=0)
        spool.state(status="running", started_at=time.time(), child_pid=child.pid)
        # Fork/preexec happens before any Python threads exist in the guardian.
        threading.Thread(target=serve, args=(spool, ready), daemon=True).start()
        serving = True
        if not ready.wait(5):
            raise OSError("Private guardian channel could not start.")
        for pipe, name in ((child.stdout, "stdout"), (child.stderr, "stderr")):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, name)
        os.set_blocking(child.stdin.fileno(), False)
        sending, pending = None, memoryview(b"")
        stdout_bytes = 0
        killed_at = None
        while child.poll() is None or selector.get_map():
            state = spool.state()
            expired = time.monotonic() >= deadline
            if child.poll() is None and (state["cancel_requested"] or stopped or expired or result["protocol_error"]):
                result["cancelled"] = bool(state["cancel_requested"] or stopped)
                if expired:
                    result["protocol_error"] = result["protocol_error"] or "runtime_timeout"
                kill_sandbox_processes()
                killed_at = killed_at or time.monotonic()
            if child.poll() is not None:
                kill_sandbox_processes()  # A setsid descendant cannot keep this namespace live.
                killed_at = killed_at or time.monotonic()
            if killed_at is not None and time.monotonic() - killed_at > 3:
                break
            if child.poll() is None and sending is None and not result["protocol_error"]:
                with spool.database() as db:
                    row = db.execute("""SELECT d.delivery_id,m.frame FROM deliveries d JOIN messages m
                        ON m.direction='outbound' AND m.message_id=d.message_id
                        WHERE d.phase='queued' ORDER BY d.rowid LIMIT 1""").fetchone()
                    if row:
                        sending = row["delivery_id"]
                        pending = memoryview(spool.stdin_line(row["frame"]))
                        db.execute("UPDATE deliveries SET phase='sending' WHERE delivery_id=?", (sending,))
                if sending is not None:
                    selector.register(child.stdin, selectors.EVENT_WRITE, "stdin")
            for key, _ in selector.select(0.02):
                pipe, name = key.fileobj, key.data
                if name == "stdin":
                    try:
                        count = os.write(pipe.fileno(), pending[:65536])
                        pending = pending[count:]
                        with spool.database() as db:
                            db.execute("UPDATE deliveries SET offset=offset+?,phase=? WHERE delivery_id=?",
                                       (count, "sent" if not pending else "sending", sending))
                        if not pending:
                            selector.unregister(pipe)
                            sending = None
                    except BrokenPipeError:
                        selector.unregister(pipe)
                        pipe.close()
                        result["protocol_error"] = result["protocol_error"] or "input_closed"
                else:
                    data = os.read(pipe.fileno(), 8192)
                    if not data:
                        selector.unregister(pipe)
                        pipe.close()
                        continue
                    if name == "stderr":
                        result["stderr_bytes"] += len(data)
                        captured.extend(data[:max(0, config["max_stderr_bytes"] - len(captured))])
                        if result["stderr_bytes"] > config["max_stderr_bytes"]:
                            result["stderr_truncated"] = True
                            result["protocol_error"] = result["protocol_error"] or "stderr_limit"
                    else:
                        stdout_bytes += len(data)
                        if result["protocol_error"]:
                            continue
                        if stdout_bytes > config["max_journal_bytes"]:
                            result["protocol_error"] = result["protocol_error"] or "stdout_limit"
                            continue
                        incoming.extend(data)
                        while b"\n" in incoming:
                            frame, _, rest = incoming.partition(b"\n")
                            incoming = bytearray(rest)
                            try:
                                if len(frame) + 1 > config["max_line_bytes"]:
                                    raise ValueError("Output line too large.")
                                spool.receive_stdout(bytes(frame))
                            except Exception:
                                spool.error("invalid_output", bytes(frame))
                                result["protocol_error"] = result["protocol_error"] or "invalid_output"
                                break
                        if len(incoming) >= config["max_line_bytes"]:
                            spool.error("output_line_limit", bytes(incoming))
                            incoming.clear()
                            result["protocol_error"] = result["protocol_error"] or "output_line_limit"
        kill_sandbox_processes()
        result["exit_code"] = child.wait(timeout=3)
        if incoming:
            spool.error("partial_output", bytes(incoming))
            result["protocol_error"] = result["protocol_error"] or "partial_output"
    except Exception:
        if child is None and deadline is not None and time.monotonic() >= deadline:
            result["protocol_error"] = "runtime_timeout"
        result["protocol_error"] = result["protocol_error"] or "guardian_capture_failed"
        kill_sandbox_processes()
        if child is not None:
            try:
                result["exit_code"] = child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
    finally:
        selector.close()
    if not serving:
        threading.Thread(target=serve, args=(spool, ready), daemon=True).start()
        if not ready.wait(5):
            return 2
    cleanup_deadline = time.monotonic() + 5
    while time.monotonic() < cleanup_deadline:
        kill_sandbox_processes()
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        if not sandbox_processes():
            break
        time.sleep(0.02)
    empty = not sandbox_processes()
    try:
        result["stderr"] = captured.decode("utf-8")
    except UnicodeDecodeError:
        spool.error("invalid_stderr_utf8", bytes(captured))
        result["protocol_error"] = result["protocol_error"] or "invalid_stderr_utf8"
    terminal = empty and (child is None or result["exit_code"] is not None)
    status = "cancelled" if result["cancelled"] else "succeeded" if result["exit_code"] == 0 and not result["protocol_error"] else "failed"
    spool.state(status=status if terminal else "running", uncertainty=not terminal,
                ended_at=time.time() if terminal else None, result=result, sandbox_empty=empty)
    if terminal:
        retain_evidence()
    while True:
        time.sleep(1)  # Persistent evidence service; disposal is an operator action.


if __name__ == "__main__":
    sys.exit(main())
