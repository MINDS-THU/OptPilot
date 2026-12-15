"""Real Linux PID namespace, real SDK journals, controller detach and recovery.

No production launch qualification. Tests use a separately prepared, pinned
Linux/aarch64 dependency directory. They neither download nor build an image.
"""

import json
import os
from pathlib import Path
import select
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import test_docker_execution_deadline_real as native
import test_guarded_batch_adapter as unit
from optpilot._docker_execution_host_guard import _verify_target
from optpilot._evaluation_execution_deadlines import hard_terminal
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import accept_request
from optpilot._guarded_batch_adapter import reconcile_guarded_adapter
from optpilot.batch_adapter_runtime import freeze_batch_adapter_program
from optpilot.definition_resources import materialize_resource
from optpilot.docker_execution_backend import DockerExecutionBackend


_DETACHED = """import os,sys,subprocess
assert os.getuid()==65532 and not os.path.exists('/var/run/docker.sock')
subprocess.Popen([sys.executable,'-c','''
import os,signal,time,json
signal.signal(signal.SIGTERM,signal.SIG_IGN)
assert os.getpid()==os.getsid(0) and os.getppid()!=1
with open("/work/started","x") as stream:
    json.dump([os.getppid(),os.getpid(),os.getsid(0),os.getuid()],stream)
time.sleep(120)
'''],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
from optpilot._batch_adapter_guarded import main
raise SystemExit(main())
"""


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1" and
    os.environ.get("OPTPILOT_TEST_GUARDED_BATCH") == "1" and os.environ.get("OPTPILOT_TEST_ADAPTER_DEPS"),
    "opt-in isolated Adapter experiment requires fixed Linux dependencies")
class GuardedAdapterNativeTests(unit.Fixture, unittest.TestCase):
    daemon_clock = native.RealHardDeadlineTests.daemon_clock

    def setup_adapter(self, *, stall=False):
        temp = tempfile.TemporaryDirectory(prefix="optpilot-guarded-adapter-")
        self.addCleanup(temp.cleanup)
        self.root, self.image = Path(temp.name).resolve(), native.IMAGE
        store = self.root / "store"
        program = freeze_batch_adapter_program(store)
        def compose(path):
            if stall:
                (path / "entry.py").write_text(_DETACHED)
            source = materialize_resource(store, program["source"], self.root / "adapter-program")
            shutil.copytree(source, path, dirs_exist_ok=True)
        self.configure(20 if stall else 60, dependencies=Path(os.environ["OPTPILOT_TEST_ADAPTER_DEPS"]),
                       compose=compose, command=["python", "entry.py"] if stall else None)
        self.addCleanup(native.RealHardDeadlineTests.cleanup, self)
        self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        self.clock = self.daemon_clock()
        self.start()

    def start(self):
        try:
            with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=self.clock):
                self.host = self.activate()
        except Exception:
            job = self.backend.journal.read("adapter:" + self.run_id)
            if job and job["container_id"]:
                current = self.backend._inspect(job["container_id"], job["request"])
                self.assertEqual(current["Id"], job["container_id"])
                print(json.dumps(current["State"]), flush=True)
                print(str(self.backend.submission_result("adapter:" + self.run_id).get("value"))[:1100], flush=True)
            raise
        self.addCleanup(self.host.close)
        self.assertEqual(self.host.deadline, self.deadline)
        self.execution_id = self.host.execution_id

    def wire(self, name, params):
        request = {"id": "original-" + name, "method": name, "params": params}
        self.host.process.stdin.write(json.dumps(request).encode() + b"\n")
        self.assertTrue(select.select([self.host.process.stdout], [], [], 5)[0])
        result = json.loads(self.host.process.stdout.readline(1024 * 1024))
        self.assertEqual(result["outcome"], "ok", result)
        return result["value"]

    def open_system(self):
        document = self.fixture["documents"]
        config = document["environment"]["spec"]["config"]
        initial = document["evaluation"]["spec"]["procedure_options"]["initial"]
        opened = self.wire("open", {"mode": "create", "config": config, "initial": initial, "events": []})
        meta = self.host.session_metadata(opened["connection_id"])
        self.assertEqual(meta["system_id"], opened["system_id"])
        self.assertEqual(meta["provider_id"], self.host.provider_id)
        return opened

    def evidence(self, status, **fields):
        execution = read_execution(self.store, self.execution_id)
        self.assertTrue(hard_terminal(execution))
        self.assertEqual(execution["state"]["status"], status)
        state = execution["state"]["native"]
        self.assertTrue(state["hard_stop"]["on_time"])
        self.assertEqual(state["state"]["Pid"], 0)
        self.assertEqual(state["restart_count"], 0)
        self.assertNotEqual(execution["result"]["status"], "pending")
        with self.backend.journal.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0], 1)
        print(json.dumps({"admitted": self.run["admitted_at"], "deadline": self.deadline,
            "mechanism_only": True, "substituted_vm_clock": True, "release_intents": 1,
            "container": execution["backend_execution_id"], "execution_id": self.execution_id, "status": status,
            "provider_id": self.host.provider_id, "dependencies": self.launch.dependencies,
            "native": state, **fields}), flush=True)

    def test_reconnect_and_finish(self):
        self.setup_adapter()
        opened = self.open_system()
        fixed = (self.host.identity, self.host.provider_id, self.host.execution_id)
        self.host.close()
        self.start()
        self.assertEqual((self.host.identity, self.host.provider_id, self.host.execution_id), fixed)
        self.assertEqual(self.open_system(), opened)
        close = self.wire("close", {"connection_id": opened["connection_id"], "action": "terminate"})
        self.assertTrue(close["terminated"])
        transport = self.host.attach()
        request = accept_request(self.store, channel="adapter", scope_id="", request_id="describe-fixed",
            method="describe", params=None, environment_version=self.environment, evaluation_run_id=self.run_id)
        result = transport.submit(request["journal_id"], timeout=5).result(timeout=10)
        self.assertEqual(result["terminal"]["value"]["open_modes"], ["create"])
        while not self.host.finish_guarded():
            self.assertLess(time.time(), self.deadline)
            time.sleep(.05)
        self.host.close()
        with self.assertRaisesRegex(ValueError, "terminal Adapter"), patch.object(self.backend, "submit") as submit:
            self.activate()
        submit.assert_not_called()
        self.evidence("succeeded", replayed_session=opened, logical_close=close)

    def test_paused_descendant_and_observe_only_recovery(self):
        self.setup_adapter(stall=True)
        opened = self.open_system()
        job = self.backend.journal.read(self.host.submission)
        identity = self.host.identity
        current = self.backend._inspect(identity, self.host.request)
        self.assertTrue(_verify_target(current, job))
        marker = self.backend._command(["container", "exec", "--user", "65532:65532", identity, "/bin/cat", "/work/started"])
        self.assertEqual(marker.returncode, 0)
        child = json.loads(marker.stdout)
        self.assertEqual(child[1], child[2])
        self.assertNotEqual(child[0], child[1])
        self.assertEqual(child[3], 65532)
        self.host.close()
        self.assertTrue(_verify_target(self.backend._inspect(identity, self.host.request), job))
        self.assertLess(time.time(), self.deadline - 5)
        pause = self.backend._command(["container", "pause", identity])
        self.assertEqual(pause.returncode, 0, pause.stderr)
        paused = self.backend._inspect(identity, self.host.request)["State"]
        self.assertTrue(paused["Paused"])
        # No controller polling, stop dispatch or unpause until after the
        # original cutoff. The local watchdog cannot run while paused.
        time.sleep(max(0, self.deadline + .25 - time.time()))
        after = self.backend._inspect(identity, self.host.request)["State"]
        self.assertEqual(after["Status"], "exited")
        self.assertEqual(after["StartedAt"], paused["StartedAt"])
        owner = DockerExecutionBackend(**self.backend.config)
        try:
            with patch.object(owner, "submit") as submit, patch.object(owner, "cancel") as cancel:
                for _ in range(2):
                    self.assertTrue(reconcile_guarded_adapter(self.store, self.run_id, self.execution_id, owner))
                submit.assert_not_called()
                cancel.assert_not_called()
        finally:
            if owner._engine_reader is not None:
                owner._engine_reader.close()
        self.evidence("failed", detached_child=child, paused=paused, opened_session=opened,
                      reconciled=time.time(), logical_close=None)
