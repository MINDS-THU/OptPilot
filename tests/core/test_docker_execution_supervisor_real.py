"""Opt-in real guard failover on one controlled container per test."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from optpilot.definition_resources import materialize_resource
from optpilot.docker_execution_backend import DockerExecutionBackend
from tests.core import test_docker_execution_deadline_real as single


_SUPERVISOR = r'''
import json,os,sys,threading,time
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from optpilot import _docker_execution_supervisor as standby
from optpilot._content_identity import request_digest
from optpilot.docker_execution_backend import DockerExecutionBackend
saved=json.loads(Path(sys.argv[1]).read_text())
backend=DockerExecutionBackend(**saved["config"])
status=json.loads(Path(sys.argv[2]).read_text())
offer={"submission":"controller-loss", "backend_id":saved["request"]["backend_id"],
       "container_id":status["backend_execution_id"],"request_digest":request_digest(saved["request"]),
       "deadline":saved["request"]["hard_deadline"]}
fault=saved["fault"]
if fault=="startup":
    standby._CHILD="import os;os._exit(92)"
if fault=="before-release":
    standby._CHILD=standby._CHILD.replace("\n_guard_main()", """
import os
from optpilot import _docker_execution_supervisor as active
active._mark=lambda marker: os._exit(93)
_guard_main()""")
if fault=="refuse":
    run=standby._run_guard
    def refuse(payload,cutoff):
        data=json.loads(payload)
        data["pin"]="different-start-identity"
        return run(json.dumps(data).encode(),cutoff)
    standby._run_guard=refuse
if fault=="execution":
    # Only a Popen handle belonging to this test can be killed. The trigger
    # is written after confirmed program startup and controller death.
    spawn=standby._spawn_guard
    def supervised_child():
        process=spawn()
        def interrupt():
            while process.poll() is None:
                if Path(sys.argv[4]).is_file():
                    process.kill()
                    break
                time.sleep(.01)
        threading.Thread(target=interrupt,daemon=True).start()
        return process
    standby._spawn_guard=supervised_child
try:
    receipt=standby.supervise_one(backend,offer,armed=lambda event:Path(sys.argv[3]).write_text(json.dumps(event)))
    print(json.dumps(receipt),flush=True)
finally:
    if backend._engine_reader is not None: backend._engine_reader.close()
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1", "opt-in POSIX Docker tests")
class AutomaticGuardRealTests(unittest.TestCase):
    setUp = single.RealHardDeadlineTests.setUp
    cleanup = single.RealHardDeadlineTests.cleanup
    input = single.RealHardDeadlineTests.input
    daemon_clock = single.RealHardDeadlineTests.daemon_clock
    finish = single.RealHardDeadlineTests.finish

    def test_guard_exits_before_initial_authority(self):
        self.exercise("startup", "startup", 1, 1)

    def test_guard_dies_during_frozen_work_with_dead_controller(self):
        self.exercise("execution", "stop_only", 1, 1)

    def test_primary_dies_after_release_intent_before_ack(self):
        self.exercise("before-release", "stop_only", 1, 0)

    def test_changed_pin_is_refused_without_another_release(self):
        self.exercise("refuse", "refused", 0, 0)

    def test_normal_primary_completion_has_no_takeover(self):
        self.exercise("normal", "none", 1, 1)

    def exercise(self, fault, expected, intent_count, release_count):
        self.backend = DockerExecutionBackend(self.root / "supervised", resource_store=self.store,
            image_id=single.IMAGE, hard_wall_time=True, native_engine_reads=True,
            meter_execution_count=True, timeout_seconds=30)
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
        deadline = time.time() + 12
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            prepared = self.backend.prepare(value, [{"meter": "wall_time_seconds", "deadline": deadline,
                                                     "enforcement": "hard"}])
        self.assertTrue(prepared["ready"], prepared)
        config, launched, armed, interrupt = [self.root / name for name in ("config", "launched", "armed", "interrupt")]
        config.write_text(json.dumps({"config": self.backend.config, "request": prepared["request"],
                                      "substituted_clock": True, "freeze": bool(release_count), "fault": fault}))
        options = dict(cwd=frozen, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       start_new_session=True, close_fds=True)
        with subprocess.Popen([sys.executable, "-B", "-c", single._CONTROLLER, config, launched, armed],
                              env={**os.environ, "PYTHONPATH": str(frozen)}, **options) as controller:
            until = time.monotonic() + 8
            while not launched.is_file() and time.monotonic() < until and controller.poll() is None:
                time.sleep(.025)
            if not launched.is_file():
                self.fail(str(controller.communicate(timeout=5)))
            initial = json.loads(launched.read_text())
            identity = initial["backend_execution_id"]
            with subprocess.Popen([sys.executable, "-I", "-B", "-c", _SUPERVISOR, config, launched, armed,
                                   interrupt], **options) as standby:
                _, error = controller.communicate(timeout=10)
                self.assertEqual(controller.returncode, 91, error)
                gone = time.time_ns()
                if release_count:
                    current = self.backend.inspect("controller-loss", identity)
                    self.assertTrue(current["native"]["state"]["Paused"], current)
                if fault == "execution":
                    with self.backend.journal.lock("controller-loss"):
                        interrupt.touch()
                        output, error = standby.communicate(timeout=16)
                else:
                    output, error = standby.communicate(timeout=16)
                self.assertEqual(standby.returncode, 0, error)
        receipt = json.loads(output)
        self.assertEqual(receipt["deadline"], deadline)
        self.assertEqual(receipt["takeover"], expected, receipt)
        self.assertEqual(receipt["primary_exit"], {"startup": 92, "before-release": 93,
                         "execution": -9}.get(fault, 0), receipt)
        if fault == "execution":
            self.assertLess(gone, receipt["primary_observed_at_ns"])
            self.assertTrue(receipt["primary_armed"])
            self.assertFalse(receipt["release_reserved"])
        if fault == "refuse":
            self.assertTrue(receipt["primary_refused"])
            self.assertFalse(receipt["terminal"])
        else:
            self.assertTrue(receipt["terminal"], receipt)
            self.assertTrue(receipt["stop"]["on_time"])
        self.backend._engine_reader.close()
        self.backend = DockerExecutionBackend(**self.backend.config)
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=proof):
            replayed = self.backend.submit("controller-loss", prepared["request"])
        self.assertEqual(replayed["backend_execution_id"], identity)
        state, result = self.finish("controller-loss")
        self.assertEqual(state["backend_execution_id"], identity)
        self.assertEqual(state["native"]["state"]["Pid"], 0)
        self.assertEqual(state["native"]["state"]["StartedAt"], initial["native"]["state"]["StartedAt"])
        self.assertTrue(state["native"]["hard_stop"]["on_time"])
        self.assertEqual(self.backend.budget_usage("controller-loss", identity)[0]["amount"], 1)
        logs = self.backend._command(["container", "logs", identity])
        self.assertEqual(logs.returncode, 0, logs.stderr)
        releases = logs.stderr.count(b"optpilot.host-released.v1 ")
        self.assertEqual(releases, release_count)
        self.assertEqual(logs.stderr.count(b"optpilot.waiting-for-host.v1"), 1)
        with self.backend.journal.database() as db:
            intents = db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0]
        self.assertEqual(intents, intent_count)
        if destination := os.environ.get("OPTPILOT_HARD_DEADLINE_EVIDENCE"):
            path = Path(destination)
            path.mkdir(parents=True, exist_ok=True)
            report = {"qualification": False, "clock_substituted": True, "fault": fault,
                      "controller_gone_at_ns": gone, "implementation": self.backend.implementation,
                      "capture": result["status"], "state": state["native"]["state"],
                      "stop": state["native"]["hard_stop"], "receipt": receipt, "release_intents": intents,
                      "pid1_releases": releases, "same_execution_after_replay": True, "count": 1}
            (path / f"{fault}.json").write_text(json.dumps(report, indent=2) + "\n")
