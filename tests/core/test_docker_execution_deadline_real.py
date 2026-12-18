"""Real frozen guardian watchdog tests; substituted VM proof is not qualification.

The production gate is tested without substitution. Mechanism tests explicitly
supply the daemon's clock proof so Docker Desktop can exercise the guardian;
production hard-wall-time negotiation remains unsupported on every platform.
"""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.docker_execution_backend import DockerExecutionBackend
from tests.core.test_docker_execution_backend_real import IMAGE


_CONTROLLER = '''
import json, os, sys, time
from pathlib import Path
from optpilot.docker_execution_backend import DockerExecutionBackend
saved=json.loads(Path(sys.argv[1]).read_text())
backend=DockerExecutionBackend(**saved["config"])
# Mechanism-only: bypass no other production boundary and use the exact clock
# observed in the real Docker daemon's trusted probe. Never a qualification.
if saved["substituted_clock"]:
    backend._qualified_hard_clock_basis=lambda:saved["request"]["hard_clock"]
status=backend.submit("controller-loss",saved["request"])
pending=Path(sys.argv[2]).with_suffix(".pending")
pending.write_text(json.dumps(status))
pending.replace(sys.argv[2])
if saved.get("freeze"):
    identity=status["backend_execution_id"]
    until=time.monotonic()+8
    while not Path(sys.argv[3]).is_file():
        if time.monotonic()>=until: raise RuntimeError("The independent host guard did not arm")
        time.sleep(.025)
    for _ in range(15):
        check=backend._command(["container","exec","--user","65532:65532",identity,"/usr/bin/test","-f","/work/ready"])
        if check.returncode==0:
            break
        time.sleep(.05)
    else:
        raise RuntimeError("The controlled test program never started")
    paused=backend._command(["container","pause",identity])
    assert paused.returncode==0,paused.stderr
    status=backend.inspect("controller-loss",identity)
    assert status["native"]["state"]["Paused"]
os._exit(91)
'''


_HOST_GUARD = '''
import json,os,sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from optpilot._content_identity import request_digest
from optpilot._docker_execution_host_guard import watch_one
from optpilot.docker_execution_backend import DockerExecutionBackend
saved=json.loads(Path(sys.argv[1]).read_text())
backend=DockerExecutionBackend(**saved["config"])
status=json.loads(Path(sys.argv[2]).read_text())
offer={"submission":"controller-loss", "backend_id":saved["request"]["backend_id"],
       "container_id":status["backend_execution_id"],"request_digest":request_digest(saved["request"]),
       "deadline":saved["request"]["hard_deadline"]}
def armed(evidence):
    Path(sys.argv[3]).write_text(json.dumps(evidence))
    if saved.get("die_before_signal"):
        os._exit(92)
try:
    print(json.dumps(watch_one(backend,offer,armed=armed)),flush=True)
finally:
    if backend._engine_reader is not None: backend._engine_reader.close()
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1", "opt-in POSIX Docker tests")
class RealHardDeadlineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-hard-deadline-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.backend = DockerExecutionBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE,
                                              hard_wall_time=True, timeout_seconds=30, max_output_bytes=2048,
                                              meter_execution_count=True)
        self.addCleanup(self.cleanup)
        self.source = self.root / "source"
        self.source.mkdir()

    def cleanup(self):
        with self.backend.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            job = self.backend.journal.read(submission)
            try:
                native = self.backend._inspect(job["container_id"] or job["name"], job["request"])
            except OSError:
                if job["container_id"] is None:
                    continue
                raise
            self.assertEqual(native["Name"], "/" + job["name"])
            self.assertRegex(native["Id"], r"^[a-f0-9]{64}$")
            if job["container_id"] is not None:
                self.assertEqual(native["Id"], job["container_id"])
            removed = self.backend._command(["container", "rm", "--force", native["Id"]])
            self.assertEqual(removed.returncode, 0, removed.stderr)
        if self.backend._engine_reader is not None:
            self.backend._engine_reader.close()
        for directory, _, _ in os.walk(self.root):
            os.chmod(directory, 0o755)

    def input(self, code):
        (self.source / "main.py").write_text(code)
        return {"source": freeze_directory(self.store, self.source), "command": ["python3", "main.py"],
                "stdin": None, "resources": []}

    def daemon_clock(self):
        # Explicit test-only trusted probe; never called by production prepare.
        self.backend._connect()
        code = ('import json,pathlib; print(json.dumps({"kind":"linux-kernel-realtime.v1",'
                '"boot_id":pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip(),'
                '"time_namespace":pathlib.Path("/proc/self/ns/time").stat().st_ino}))')
        output = self.backend._command(["container", "run", "--rm", "--pull", "never", "--network", "none",
                                        "--read-only", "--entrypoint", "/usr/local/bin/python3", IMAGE, "-I", "-c", code])
        self.assertEqual(output.returncode, 0, output.stderr)
        return json.loads(output.stdout)

    def finish(self, submission):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            state = self.backend.inspect(submission)
            if not state["uncertainty"] and state["status"] in ("succeeded", "failed", "cancelled", "rejected"):
                return state, self.backend.results(state["backend_execution_id"])
            time.sleep(.05)
        self.fail(str(state))

    def exercise_controller_loss(self, *, substitute):
        proof = self.daemon_clock() if substitute else self.backend._qualified_hard_clock_basis()
        value = self.input('''import os,subprocess,sys,time
subprocess.Popen([sys.executable,"-c","import os,time; os.setsid(); time.sleep(60)"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print("original-work-started",flush=True)
for fd in (0,1,2): os.close(fd)
time.sleep(60)
''')
        # Freeze the actual package for the process that will die. Prepared
        # implementation/guardian digests must match those immutable bytes.
        binding = self.backend.binding(self.store)
        materialize_resource(self.store, binding["adapter"]["source"], self.root / "frozen")
        hard_deadline = time.time() + 8
        context = patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof)
        with context:
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": hard_deadline,
                                                     "enforcement": "hard"}])
        self.assertTrue(prepared["ready"], prepared)
        saved = self.root / "controller.json"
        saved.write_text(json.dumps({"config": self.backend.config, "request": prepared["request"],
                                     "substituted_clock": substitute}))
        # Actual queue time belongs to this same deadline, not a fresh 8 seconds.
        time.sleep(1)
        result = subprocess.run([sys.executable, "-c", _CONTROLLER, str(saved), str(self.root / "launched.json")],
            cwd=self.root / "frozen", env={**os.environ, "PYTHONPATH": str(self.root / "frozen")},
            capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 91, result.stderr.decode())
        original = json.loads((self.root / "launched.json").read_text())
        self.assertIn("backend_execution_id", original, original)
        self.backend = DockerExecutionBackend(**self.backend.config)
        # No controller or inspect/cancel request is present at the deadline.
        time.sleep(max(0, hard_deadline + .2 - time.time()))
        state, result = self.finish("controller-loss")
        self.assertEqual(state["backend_execution_id"], original["backend_execution_id"])
        self.assertEqual(state["status"], "failed", state)
        self.assertTrue(state["native"]["hard_stop"]["on_time"])
        self.assertEqual(result["status"], "available", result)
        self.assertTrue(result["value"]["timed_out"])
        self.assertEqual(result["value"]["stdout"], "original-work-started\n")
        finished = datetime.fromisoformat(state["native"]["state"]["FinishedAt"].replace("Z", "+00:00")).timestamp()
        self.assertLessEqual(finished, hard_deadline)
        native = self.backend._json_command(["container", "inspect", original["backend_execution_id"]])[0]
        self.assertFalse(native["State"]["Running"])
        self.assertEqual(native["State"]["Pid"], 0)
        self.assertEqual(native["RestartCount"], 0)
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            self.assertEqual(self.backend.submit("controller-loss", prepared["request"]), state)
        self.assertEqual(self.backend.journal.read("controller-loss")["request"]["hard_deadline"], hard_deadline)
        evidence = {"test": self.id(), "qualification": False, "clock": proof,
                    "deadline": hard_deadline, "finished_at": finished, "native": native,
                    "result": result, "frozen_backend_source": binding["adapter"]["source"],
                    "worker": self.backend.worker_ref, "implementation": self.backend.implementation}
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            (path / ("mechanism.json" if substitute else "native-qualification.json")).write_text(json.dumps(evidence, indent=2) + "\n")

    def test_production_gate_never_trusts_an_unqualified_vm_clock(self):
        value = self.input("print('never-started')")
        try:
            self.backend._qualified_hard_clock_basis()
        except ValueError as error:
            self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": time.time() + 10,
                                                      "enforcement": "hard"}])
            self.assertFalse(prepared["ready"])
            self.assertIn(str(error), prepared["issues"])
            with self.backend.journal.database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        else:
            self.fail("Production hard wall-time must remain unqualified.")

    def test_real_watchdog_mechanism_with_explicit_test_clock_substitution(self):
        self.exercise_controller_loss(substitute=True)

    def test_independent_host_guard_stops_frozen_container_after_controller_loss(self):
        self.exercise_host_gate(replace_guard=False)

    def test_guard_recovery_after_release_uses_same_id_and_does_not_release_again(self):
        self.exercise_host_gate(replace_guard=True)

    def exercise_host_gate(self, *, replace_guard):
        self.backend = DockerExecutionBackend(self.root / "guard-backend", resource_store=self.store, image_id=IMAGE,
            hard_wall_time=True, native_engine_reads=True, meter_execution_count=True, timeout_seconds=30)
        proof = self.daemon_clock()
        value = self.input('''import os,subprocess,sys,time
assert not os.path.exists("/var/run/docker.sock") and not os.environ.get("DOCKER_HOST")
subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session=True)
open("/work/ready","x").close()
time.sleep(60)
''')
        binding = self.backend.binding(self.store)
        frozen = self.root / "frozen"
        materialize_resource(self.store, binding["adapter"]["source"], frozen)
        deadline = time.time() + 14
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": deadline,
                                                     "enforcement": "hard"}])
        self.assertTrue(prepared["ready"], prepared)
        config, launched, armed = (self.root / name for name in ("config.json", "launched.json", "armed.json"))
        config.write_text(json.dumps({"config": self.backend.config, "request": prepared["request"],
                                      "substituted_clock": True, "freeze": True}))
        options = dict(cwd=frozen, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       start_new_session=True, close_fds=True)
        # Two separate OS sessions. Only the short-lived controller creates
        # the original container and pauses it after the program starts.
        with subprocess.Popen([sys.executable, "-B", "-c", _CONTROLLER, config, launched, armed],
                              env={**os.environ, "PYTHONPATH": str(frozen)}, **options) as controller:
            until = time.monotonic() + 8
            while not launched.is_file() and time.monotonic() < until and controller.poll() is None:
                time.sleep(.025)
            if not launched.is_file():
                self.fail(str(controller.communicate(timeout=5)))
            original = json.loads(launched.read_text())
            identity = original["backend_execution_id"]
            # Deliberately leave the container unsupervised. PID 1 can run
            # but neither the test user program nor its descendants may.
            time.sleep(.5)
            before = self.backend._command(["container", "logs", identity])
            self.assertEqual(before.stderr, b"optpilot.waiting-for-host.v1\n")
            self.assertEqual(before.stdout, b"")
            check = self.backend._command(["container", "exec", "--user", "65532:65532",
                                           identity, "/usr/bin/test", "!", "-f", "/work/ready"])
            self.assertEqual(check.returncode, 0, check.stderr)
            initial_guard = None
            with subprocess.Popen([sys.executable, "-I", "-B", "-c", _HOST_GUARD, config, launched, armed],
                                  **options) as guard:
                _, errors = controller.communicate(timeout=10)
                self.assertEqual(controller.returncode, 91, errors)
                disconnected = time.time_ns()
                self.assertTrue(armed.is_file(), errors)
                initial_guard = json.loads(armed.read_text())
                self.assertEqual(initial_guard["guard_pid"], guard.pid)
                self.assertTrue(initial_guard["release_reserved"])
                self.assertTrue(self.backend.inspect("controller-loss", identity)["native"]["state"]["Paused"])
                self.assertIsNone(self.backend.budget_usage("controller-loss"))
                if replace_guard:
                    # Kill only the process we started in this test and wait
                    # for it before reattaching, while the target stays paused.
                    guard.kill()
                    guard.communicate(timeout=4)
                    self.assertLess(guard.returncode, 0)
                else:
                    with self.backend.journal.lock("controller-loss"):
                        data, error = guard.communicate(timeout=18)
                    self.assertEqual(guard.returncode, 0, error)
                    receipt = json.loads(data)
                    self.assertEqual(receipt["guard_pid"], guard.pid)
                self.assertNotEqual(guard.pid, controller.pid)
            if replace_guard:
                with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
                    replayed = self.backend.submit("controller-loss", prepared["request"])
                self.assertEqual(replayed["backend_execution_id"], identity)
                self.assertTrue(replayed["native"]["state"]["Paused"])
                replacement = subprocess.run([sys.executable, "-I", "-B", "-c", _HOST_GUARD, config,
                                              launched, self.root / "replacement.json"], timeout=18, **options)
                self.assertEqual(replacement.returncode, 0, replacement.stderr)
                receipt = json.loads(replacement.stdout)
                self.assertNotEqual(receipt["guard_pid"], initial_guard["guard_pid"])
                self.assertFalse(receipt["release_reserved"])
                self.assertIsNone(receipt["release_requested_at_ns"])
            else:
                self.assertEqual(receipt["release_http_status"], 204)
                self.assertLessEqual(receipt["armed_at_ns"], receipt["release_requested_at_ns"])
                self.assertLess(receipt["release_requested_at_ns"], disconnected)
        logs = self.backend._command(["container", "logs", identity])
        self.assertEqual(logs.stderr.count(b"optpilot.host-released.v1 "), 1)
        with self.backend.journal.database() as db:
            intents = db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0]
        self.assertEqual(intents, 1)
        self.assertEqual(receipt["deadline"], deadline)
        self.assertLess(initial_guard["armed_at_ns"], disconnected)
        self.assertLess(disconnected, receipt["cutoff_ns"])
        self.assertGreaterEqual(receipt["stop_requested_at_ns"], receipt["cutoff_ns"])
        self.assertTrue(receipt["paused"])
        self.assertEqual(receipt["stop_http_status"], 204)
        self.assertTrue(receipt["terminal"])
        self.assertTrue(receipt["stop"]["on_time"], receipt)
        self.assertEqual(receipt["pid"], 0)
        self.backend._engine_reader.close()
        self.backend = DockerExecutionBackend(**self.backend.config)
        state, result = self.finish("controller-loss")
        self.assertEqual(state["backend_execution_id"], original["backend_execution_id"])
        self.assertEqual(state["status"], "failed", state)
        self.assertEqual(state["native"]["hard_stop"], receipt["stop"])
        self.assertEqual(result["status"], "incomplete")
        self.assertNotIn("value", result)
        self.assertEqual(self.backend.budget_usage("controller-loss")[0]["amount"], 1)
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            report = {"qualification": False, "controller_gone_at_ns": disconnected, "clock_substituted": True,
                      "implementation": self.backend.implementation, "capture": result["status"],
                      "state": state["native"]["state"], "receipt": receipt}
            report.update(first_armed_at_ns=initial_guard["armed_at_ns"], release_intents=intents,
                          pid1_releases=logs.stderr.count(b"optpilot.host-released.v1 "), recovered=replace_guard,
                          no_user_work_before_guard=True)
            filename = "host-recovered.json" if replace_guard else "host-guard.json"
            (path / filename).write_text(json.dumps(report, indent=2) + "\n")

    def test_unattended_native_guardian_expires_without_user_work_or_restart(self):
        self.exercise_absent_guard(die_before_signal=False)

    def test_lost_release_authority_cannot_be_replayed(self):
        self.exercise_absent_guard(die_before_signal=True)

    def exercise_absent_guard(self, *, die_before_signal):
        self.backend = DockerExecutionBackend(self.root / "no-guard", resource_store=self.store, image_id=IMAGE,
            hard_wall_time=True, native_engine_reads=True, meter_execution_count=True, timeout_seconds=30)
        proof = self.daemon_clock()
        value = self.input('print("ERROR: user program started",flush=True)')
        frozen = self.root / "frozen"
        binding = self.backend.binding(self.store)
        materialize_resource(self.store, binding["adapter"]["source"], frozen)
        deadline = time.time() + 9
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": deadline,
                                                     "enforcement": "hard"}])
            self.assertTrue(prepared["ready"], prepared)
            status = self.backend.submit("controller-loss", prepared["request"])
        self.assertEqual(status["status"], "running", status)
        identity = status["backend_execution_id"]
        if die_before_signal:
            args = [self.root / filename for filename in ("config.json", "launched.json", "armed.json")]
            args[1].write_text(json.dumps(status))
            for crash in (True, False):
                args[0].write_text(json.dumps({"config": self.backend.config, "request": prepared["request"],
                                               "die_before_signal": crash}))
                process = subprocess.run([sys.executable, "-I", "-B", "-c", _HOST_GUARD, *args],
                    cwd=frozen, start_new_session=True, close_fds=True, capture_output=True, timeout=14)
                self.assertEqual(process.returncode, 92 if crash else 0, process.stderr)
                if not crash:
                    self.assertFalse(json.loads(process.stdout)["release_reserved"])
        self.backend._engine_reader.close()
        self.backend = DockerExecutionBackend(**self.backend.config)
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            replayed = self.backend.submit("controller-loss", prepared["request"])
        self.assertEqual(replayed["backend_execution_id"], identity)
        state, result = self.finish("controller-loss")
        self.assertEqual(state["status"], "failed")
        self.assertTrue(state["native"]["hard_stop"]["on_time"])
        self.assertEqual(state["backend_execution_id"], identity)
        logs = self.backend._command(["container", "logs", identity])
        self.assertEqual(logs.stderr, b"optpilot.waiting-for-host.v1\n")
        self.assertNotIn(b"ERROR: user program started", logs.stdout)
        if not die_before_signal:
            self.assertTrue(result["value"]["timed_out"])
            self.assertIsNone(result["value"]["exit_code"])
            self.assertEqual(result["value"]["stdout"], "")
        with self.backend.journal.database() as db:
            intents = db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0]
        self.assertEqual(intents, int(die_before_signal))
        self.assertEqual(self.backend.budget_usage("controller-loss")[0]["amount"], 1)
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            report = {"qualification": False, "clock_substituted": True, "lost_before_signal": die_before_signal,
                      "capture": result["status"], "state": state["native"]["state"],
                      "stop": state["native"]["hard_stop"], "release_intents": intents,
                      "pid1_releases": 0, "same_execution_after_replay": True, "count": 1}
            filename = "release-lost.json" if die_before_signal else "unattended.json"
            (path / filename).write_text(json.dumps(report, indent=2) + "\n")

    def test_late_container_start_never_launches_user_work(self):
        proof = self.daemon_clock()
        value = self.input("print('must-not-launch')")
        # Allow cold Docker Desktop startup to reach the program launch gate.
        # The original three-second window left just one second for create.
        cutoff = time.time() + 8
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": cutoff,
                                                     "enforcement": "hard"}])
            self.assertTrue(prepared["ready"], prepared)
            command = self.backend._command
            start_dispatched = []

            def delayed(arguments, **kwargs):
                if arguments[:2] == ["container", "start"]:
                    start_dispatched.append(True)
                    time.sleep(max(0, cutoff + .1 - time.time()))
                return command(arguments, **kwargs)

            with patch.object(self.backend, "_command", side_effect=delayed):
                submitted = self.backend.submit("queued", prepared["request"])
            self.assertEqual(start_dispatched, [True], submitted)
        state, result = self.finish("queued")
        self.assertEqual(state["status"], "failed")
        self.assertFalse(state["native"]["hard_stop"]["on_time"])
        self.assertEqual(result["status"], "available", result)
        self.assertTrue(result["value"]["timed_out"])
        self.assertIsNone(result["value"]["exit_code"])
        self.assertEqual(result["value"]["stdout"], "")

    def test_overlapping_jobs_keep_original_deadline_across_pause_and_reconnect(self):
        # A per-job count grant is not a shared count reservation. Here the two
        # jobs share only the wall clock, independently of their start times.
        self.backend._connect()
        value = self.input('import time; print("started",flush=True); open("/work/ready","w").close(); time.sleep(60)')
        deadline = time.time() + 20
        limits = [{"meter": "wall_time_seconds", "deadline": deadline, "enforcement": "hard"},
                  {"meter": "docker_execution_count", "limit": 1, "enforcement": "hard"}]
        identities, requests = {}, {}
        for name in ("first", "second"):
            # Desktop gives concurrent jobs distinct time namespaces. Probe
            # again while the first is alive. The guardian *still verifies*
            # the exact boot and namespace of each test-only clock claim.
            proof = self.daemon_clock()
            with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
                prepared = self.backend.prepare(value, limits)
                self.assertTrue(prepared["ready"], prepared)
                requests[name] = prepared["request"]
                state = self.backend.submit(name, prepared["request"])
                self.assertEqual(state["status"], "running", state)
                identities[name] = state["backend_execution_id"]
                # A Running state need only mean that PID 1 started. Wait
                # for the actual program before freezing its cgroup.
                for _ in range(12):
                    ready = self.backend._command(["container", "exec", "--user", "65532:65532",
                                                   identities[name], "/usr/bin/test", "-f", "/work/ready"])
                    if ready.returncode == 0:
                        break
                    time.sleep(.05)
                else:
                    logs = self.backend._command(["container", "logs", identities[name]])
                    self.fail(str((name, ready.stderr, logs.stderr, logs.stdout)))
        self.assertNotEqual(identities["first"], identities["second"])
        paused = self.backend._command(["container", "pause", identities["first"]])
        self.assertEqual(paused.returncode, 0, paused.stderr)
        try:
            self.backend = DockerExecutionBackend(**self.backend.config)
            observed = self.backend.inspect("first")
            self.assertTrue(observed["native"]["state"]["Paused"], observed)
            self.assertEqual(observed["status"], "running")
            self.assertIsNone(self.backend.budget_usage("first"))
        finally:
            resumed = self.backend._command(["container", "unpause", identities["first"]])
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertLess(time.time(), deadline - 2)
        time.sleep(max(0, deadline + .1 - time.time()))
        records = []
        for name, identity in identities.items():
            state, result = self.finish(name)
            self.assertEqual(state["backend_execution_id"], identity)
            self.assertEqual(state["status"], "failed", state)
            stop = state["native"]["hard_stop"]
            self.assertTrue(stop["on_time"], state)
            self.assertEqual(stop["deadline"], deadline)
            self.assertEqual(state["native"]["state"]["Pid"], 0)
            self.assertTrue(result["value"]["timed_out"], result)
            self.assertEqual(result["value"]["stdout"], "started\n")
            count = self.backend.budget_usage(name, identity)
            self.assertEqual([item["amount"] for item in count], [1])
            self.assertEqual(count, [item for item in result["usage"] if item["meter"] == "docker_execution_count"])
            request = requests[name]
            with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=request["hard_clock"]):
                self.assertEqual(self.backend.submit(name, request), state)
            self.assertEqual(self.backend.budget_usage(name, identity), count)
            records.append({"name": name, "paused_and_resumed": name == "first", "stop": stop,
                            "state": state["native"]["state"], "count": count[0]["amount"]})
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            (path / "paired.json").write_text(json.dumps({"qualification": False, "jobs": records}, indent=2) + "\n")

    def test_freezer_held_across_deadline_is_a_miss_not_a_success(self):
        # Deliberately demonstrate a limit of in-container timers. A frozen
        # cgroup cannot run its PID 1 handler until an operator resumes it.
        proof = self.daemon_clock()
        value = self.input("import time; time.sleep(60)")
        deadline = time.time() + 8
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": deadline,
                                                     "enforcement": "hard"}])
            self.assertTrue(prepared["ready"], prepared)
            state = self.backend.submit("held", prepared["request"])
        self.assertEqual(state["status"], "running", state)
        identity = state["backend_execution_id"]
        time.sleep(.5)
        paused = self.backend._command(["container", "pause", identity])
        self.assertEqual(paused.returncode, 0, paused.stderr)
        try:
            time.sleep(max(0, deadline + .3 - time.time()))
            self.backend = DockerExecutionBackend(**self.backend.config)
            observed = self.backend.inspect("held")
            self.assertTrue(observed["native"]["state"]["Paused"], observed)
            self.assertEqual(observed["status"], "running")
            self.assertIsNone(self.backend.budget_usage("held"))
        finally:
            resumed = self.backend._command(["container", "unpause", identity])
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state, result = self.finish("held")
        self.assertEqual(state["backend_execution_id"], identity)
        self.assertEqual(state["status"], "failed", state)
        self.assertFalse(state["native"]["hard_stop"]["on_time"], state)
        self.assertEqual(state["native"]["state"]["Pid"], 0)
        self.assertTrue(result["status"] == "incomplete" or result["value"]["timed_out"], result)
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            (path / "frozen.json").write_text(json.dumps({"qualification": False, "still_paused_after_deadline": True,
                "stop": state["native"]["hard_stop"], "state": state["native"]["state"],
                "capture": result["status"]}, indent=2) + "\n")

    def test_external_cancel_stops_frozen_work_and_requires_exit_receipt(self):
        # Real ordinary timeout/cancellation path: no test clock or private
        # gate substitution. A cancellation request is not a terminal receipt.
        value = self.input("import time; time.sleep(60)")
        prepared = self.backend.prepare(value)
        self.assertTrue(prepared["ready"], prepared)
        state = self.backend.submit("cancel-frozen", prepared["request"])
        self.assertEqual(state["status"], "running", state)
        identity = state["backend_execution_id"]
        time.sleep(.5)
        paused = self.backend._command(["container", "pause", identity])
        self.assertEqual(paused.returncode, 0, paused.stderr)
        self.backend = DockerExecutionBackend(**self.backend.config)
        started = time.time()
        cancellation = self.backend.cancel(identity)
        self.assertTrue(cancellation["accepted"], cancellation)
        self.assertIsNone(self.backend.budget_usage("cancel-frozen", identity))
        state, result = self.finish("cancel-frozen")
        self.assertEqual(state["backend_execution_id"], identity)
        self.assertIn(state["status"], ("failed", "cancelled"), state)
        self.assertEqual(state["native"]["state"]["Pid"], 0)
        self.assertFalse(state["native"]["state"]["Running"])
        self.assertEqual(self.backend.budget_usage("cancel-frozen", identity)[0]["amount"], 1)
        with self.backend.journal.database() as db:
            record = db.execute("SELECT value FROM evidence WHERE submission=? AND kind='cancel_intent'",
                                ("cancel-frozen",)).fetchone()
            self.assertEqual(json.loads(record[0]), {"container_id": identity, "grace_seconds": 0})
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            (path / "cancel-frozen.json").write_text(json.dumps({"qualification": False, "clock_substituted": False,
                 "cancel_requested_at": started, "grace_seconds": 0, "state": state["native"]["state"],
                 "capture": result["status"]}, indent=2) + "\n")

    def test_native_exit_while_interpreter_is_blocked_with_a_detached_process(self):
        # A minimal test supervisor executes the exact staged helper, holds
        # the GIL in libc and never services Python callbacks or control RPCs.
        # Local daemon clock data is test evidence only, not host qualification.
        self.backend._connect()
        watchdog = self.root / "alarm"
        watchdog.mkdir(mode=0o755)
        code = self.backend.watchdog
        (watchdog / "_docker_execution_watchdog.py").write_bytes(code)
        probe = r'''
import ctypes,json,os,signal,subprocess,sys,time
from pathlib import Path
sys.path.insert(0,"/alarm")
from _docker_execution_watchdog import arm
absolute = sys.argv[1] == "absolute"
config = {"timeout_seconds": 30 if absolute else 1}
if absolute:
    config.update(hard_deadline=time.time()+3.5, hard_clock={
        "kind":"linux-kernel-realtime.v1",
        "boot_id":Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "time_namespace":Path("/proc/self/ns/time").stat().st_ino,
    })
started = time.time()
arm(config, cleanup_seconds=.5)
child = subprocess.Popen([sys.executable, "-I", "-c",
    "import os,time; print(os.getpid(),os.getsid(0),os.getuid(),flush=True);time.sleep(30)"],
    start_new_session=True, user=65532, group=65532, extra_groups=(),
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
print(json.dumps({"started":started,"deadline":config.get("hard_deadline"),
    "child":list(map(int,child.stdout.readline().split())),
    "pid":os.getpid(),"python_handler":callable(signal.getsignal(signal.SIGALRM))}),flush=True)
# Unlike a Python sleep, this call retains the GIL throughout.
ctypes.PyDLL(None).sleep(30)
raise SystemExit(71)
'''
        for mode in ("relative", "absolute"):
            with self.subTest(mode=mode):
                created = self.backend._command([
                    "container", "create", "--pull", "never", "--network", "none",
                    "--read-only", "--pids-limit", "16", "--memory", "128m", "--cpus", "1",
                    "--cap-drop", "ALL", "--cap-add", "SETUID", "--cap-add", "SETGID",
                    "--security-opt", "no-new-privileges", "--restart", "no",
                    "--mount", f"type=bind,src={watchdog},dst=/alarm,readonly,bind-recursive=disabled",
                    "--entrypoint", "/usr/local/bin/python3", IMAGE, "-I", "-B", "-c", probe, mode])
                self.assertEqual(created.returncode, 0, created.stderr)
                identity = created.stdout.decode().strip()
                self.assertRegex(identity, r"^[a-f0-9]{64}$")
                self.addCleanup(self.backend._command, ["container", "rm", "--force", identity])
                started = self.backend._command(["container", "start", identity])
                self.assertEqual(started.returncode, 0, started.stderr)
                waited = self.backend._command(["container", "wait", identity], timeout=10)
                logs = self.backend._command(["container", "logs", identity])
                self.assertEqual(waited.stdout.strip(), b"14", (logs.stdout, logs.stderr))
                recorded = json.loads(logs.stdout)
                self.assertEqual(recorded["pid"], 1)
                self.assertFalse(recorded["python_handler"])
                pid, sid, uid = recorded["child"]
                self.assertEqual((pid, uid), (sid, 65532))
                native = self.backend._json_command(["container", "inspect", identity])[0]
                self.assertEqual(native["Id"], identity)
                self.assertEqual(native["RestartCount"], 0)
                state = native["State"]
                self.assertEqual((state["Status"], state["Pid"], state["Running"], state["ExitCode"]),
                                 ("exited", 0, False, 14))
                self.assertFalse(state["OOMKilled"])
                finished = datetime.fromisoformat(state["FinishedAt"].replace("Z", "+00:00")).timestamp()
                self.assertGreater(finished - recorded["started"], 1)
                if mode == "absolute":
                    self.assertLessEqual(finished, recorded["deadline"])
                else:
                    self.assertLess(finished - recorded["started"], 4)
                if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
                    path = Path(destination)
                    path.mkdir(parents=True, exist_ok=True)
                    report = {"mode": mode, "qualification": False, "container_id": identity,
                              "helper_sha256": hashlib.sha256(code).hexdigest(), "probe": recorded,
                              "finished_at": finished, "native_state": state}
                    (path / f"blocked-{mode}.json").write_text(json.dumps(report, indent=2) + "\n")
