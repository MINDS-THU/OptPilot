"""Opt-in actual Docker guardian/isolation/recovery tests, with no pulls/builds."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot._content_identity import request_digest
from optpilot._native_docker_engine import DockerEngineAuthorityError
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.docker_execution_backend import DockerExecutionBackend


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1", "opt-in POSIX Docker tests")
class RealDockerBackendTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-docker-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.backend = self.open()
        self.ids = set()
        self.addCleanup(self.cleanup)
        self.count = 0

    def open(self, *, name="backend", **options):
        backend = DockerExecutionBackend(self.root / name, resource_store=self.store, image_id=IMAGE,
                                         timeout_seconds=1.2, max_output_bytes=2048, **options)
        self.addCleanup(self.close_engine, backend)
        return backend

    @staticmethod
    def close_engine(backend):
        if backend._engine_reader is not None:
            backend._engine_reader.close()

    def cleanup(self):
        # Also recover exact names admitted by this test if failure interrupted
        # the first inspect, before its native ID reached the calling test.
        with self.backend.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            try:
                native = self.backend._json_command(["container", "inspect", self.backend._name(submission)])[0]
                if native["Config"]["Labels"]["optpilot.backend"] == self.backend.backend_id:
                    self.ids.add(native["Id"])
            except OSError:
                pass
        for identity in self.ids:
            self.backend._command(["container", "rm", "--force", identity])
        self.close_engine(self.backend)
        for directory, _, _ in os.walk(self.root):
            os.chmod(directory, 0o755)

    def prepare(self, code, *, input=None, resources=(), limits=None):
        self.count += 1
        source = self.root / ("source" + str(self.count))
        source.mkdir()
        (source / "main.py").write_text(code)
        value = {"source": freeze_directory(self.store, source), "command": ["python3", "main.py"],
                 "stdin": input, "resources": list(resources)}
        prepared = self.backend.prepare(value, limits)
        self.assertTrue(prepared["ready"], prepared)
        return prepared["request"]

    def finish(self, submission, request):
        status = self.backend.submit(submission, request)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if status.get("backend_execution_id"):
                self.ids.add(status["backend_execution_id"])
            if status["status"] in ("succeeded", "failed", "cancelled") and not status["uncertainty"]:
                return status, self.backend.results(status["backend_execution_id"])
            time.sleep(0.05)
            status = self.backend.inspect(submission)
        self.fail(str(status))

    def test_native_engine_inspection_matches_cli_and_preserves_nonrecursive_isolation(self):
        self.backend = self.open(name="native-reader", native_engine_reads=True)
        request = self.prepare("import json,os\nprint(json.dumps({'uid':os.getuid()}))")
        submission = "native-reader-parity"
        status, result = self.finish(submission, request)
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(result["status"], "available", result)
        self.assertEqual(json.loads(result["value"]["stdout"]), {"uid": 65532})
        container_id = status["backend_execution_id"]
        self.ids.add(container_id)
        name = self.backend._name(submission)
        native = self.backend._inspect(name, request)
        cli_native = self.backend._json_command(["container", "inspect", container_id])[0]
        for key in ("Id", "Image", "HostConfig"):
            self.assertEqual(native[key], cli_native[key])
        # Docker does not guarantee an order for the realized mounts.
        self.assertCountEqual(native["Mounts"], cli_native["Mounts"])
        self.assertEqual(native["Config"]["Labels"]["optpilot.backend"], self.backend.backend_id)
        self.assertEqual(native["Config"]["Labels"]["optpilot.request"],
                         request_digest(self.backend.journal.read(submission)["request"]))
        self.assertEqual(len(native["HostConfig"]["Mounts"]), 3)
        for mount in native["HostConfig"]["Mounts"]:
            self.assertIs(mount["BindOptions"]["NonRecursive"], True)
            if "ReadOnlyNonRecursive" in mount["BindOptions"]:
                self.assertIs(mount["BindOptions"]["ReadOnlyNonRecursive"], True)
        self.assertTrue(all(mount["Type"] == "bind" and mount["RW"] is False for mount in native["Mounts"]))
        self.assertTrue(native["HostConfig"]["ReadonlyRootfs"])
        self.assertEqual(native["HostConfig"]["NetworkMode"], "none")
        self.assertEqual(native["HostConfig"]["CapDrop"], ["ALL"])

    def test_native_engine_retries_before_dispatch_on_the_original_container(self):
        self.backend = self.open(name="native-start-retry", native_engine_reads=True)
        request = self.prepare("print('started once')")
        submission = "native-start-retry"
        engine = self.backend._engine_reader
        start = engine.start_container

        def disconnected(container, *, before_dispatch):
            with patch.object(engine, "_verify_socket", side_effect=DockerEngineAuthorityError("Test disconnect")):
                return start(container, before_dispatch=before_dispatch)

        with patch.object(engine, "start_container", side_effect=disconnected):
            first = self.backend.submit(submission, request)
        native_id = first["backend_execution_id"]
        self.ids.add(native_id)
        self.assertTrue(first["uncertainty"])
        self.assertEqual(self.backend.journal.read(submission)["phase"], "created")
        self.assertEqual(self.backend._inspect(native_id, request)["State"]["Status"], "created")

        self.backend = self.open(name="native-start-retry", native_engine_reads=True)
        status, result = self.finish(submission, request)
        self.assertEqual((status["backend_execution_id"], status["status"]), (native_id, "succeeded"))
        self.assertEqual(result["value"]["stdout"].strip(), "started once")
        with self.backend.journal.database() as db:
            receipts = list(db.execute("SELECT kind,value FROM evidence WHERE submission=? "
                                       "AND kind IN ('create_receipt','start_receipt') ORDER BY sequence", (submission,)))
        self.assertEqual([row["kind"] for row in receipts], ["create_receipt", "start_receipt"])
        self.assertEqual(json.loads(receipts[0]["value"]), {"container_id": native_id,
                         "http_status": 201, "transport": "docker_engine"})
        self.assertEqual(json.loads(receipts[1]["value"]), {"container_id": native_id,
                         "http_status": 204, "transport": "docker_engine"})

    def test_null_zero_concurrent_retry_native_identity_and_usage(self):
        for value in (None, 0):
            request = self.prepare("import json,sys\nprint(json.dumps(json.load(sys.stdin)))", input=value)
            submission = "json-" + str(self.count)
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(lambda _: self.backend.submit(submission, request), range(2)))
            native_ids = {status.get("backend_execution_id") for status in statuses}
            self.assertEqual(len(native_ids), 1)
            self.ids.update(native_ids - {None})
            self.backend = self.open()
            status, result = self.finish(submission, request)
            self.assertEqual(status["status"], "succeeded")
            self.assertEqual(result["status"], "available", result)
            self.assertEqual(json.loads(result["value"]["stdout"]), value)
            self.assertEqual(len(result["usage"]), 1)
            self.assertGreaterEqual(result["usage"][0]["amount"], 0)
            self.assertEqual(self.backend.results(status["backend_execution_id"]), result)

    def test_count_meter_confirms_one_native_start_across_replay(self):
        self.backend = self.open(name="count-backend", meter_execution_count=True)
        limit = {"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": "hard"}
        request = self.prepare("print('counted-once')", limits=[limit])
        status, result = self.finish("counted", request)
        self.assertEqual(result["status"], "available", result)
        native_id = status["backend_execution_id"]
        self.backend = self.open(name="count-backend", meter_execution_count=True)
        self.assertEqual(self.finish("counted", request), (status, result))
        count = self.backend.budget_usage("counted", native_id)
        self.assertEqual(count, [item for item in result["usage"] if item["meter"] == EXECUTION_COUNT_METER])
        self.assertEqual([item["amount"] for item in count], [1])

    def test_child_cannot_signal_or_forge_guardian_or_read_host(self):
        grant = self.root / "grant.txt"
        grant.write_text("granted")
        resource = freeze_file(self.store, grant)
        code = '''import json,os,pathlib,signal,socket,sys
value=json.load(sys.stdin)
def denied(action):
    try: action(); return False
    except OSError: return True
grant=pathlib.Path(json.loads(os.environ['OPTPILOT_RESOURCES'])[value['ref']])
status=dict(line.split(':',1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line)
def network():
    with socket.socket() as sock:
        sock.settimeout(.1); sock.connect(('198.51.100.1',12345))
print(json.dumps({'uid':os.getuid(),'groups':os.getgroups(),
  'caps':[int(status[k],16) for k in ['CapInh','CapPrm','CapEff','CapAmb']],
  'signal':denied(lambda:os.kill(1,signal.SIGTERM)),
  'fd_read':denied(lambda:os.open('/proc/1/fd/1',os.O_WRONLY)),
  'source':denied(lambda:pathlib.Path('main.py').write_text('x')),
  'grant':grant.read_text(),'grant_chmod':denied(lambda:grant.chmod(0o777)),
  'private':denied(lambda:pathlib.Path(value['private']).read_text()),
  'network':denied(network),'secret':os.environ.get('OPTPILOT_HOST_SECRET'),
  'socket':denied(lambda:pathlib.Path('/var/run/docker.sock').read_bytes())}))
'''
        request = self.prepare(code, input={"ref": resource["ref"], "private": str(self.backend.journal.path)},
                               resources=[resource])
        with patch.dict(os.environ, {"OPTPILOT_HOST_SECRET": "never-forwarded"}):
            _, result = self.finish("isolation", request)
        self.assertEqual(result["status"], "available", result)
        value = json.loads(result["value"]["stdout"])
        self.assertEqual(value["uid"], 65532)
        self.assertEqual(value["groups"], [])
        self.assertEqual(value["caps"], [0, 0, 0, 0])
        self.assertIsNone(value["secret"])
        self.assertEqual(value["grant"], "granted")
        for key in ("signal", "fd_read", "source", "grant_chmod", "private", "network", "socket"):
            self.assertTrue(value[key], key)

    def test_actual_controller_exit_after_start_recovers_same_one_effect(self):
        request = self.prepare("print('effect-once',flush=True)")
        payload = self.root / "prepared.json"
        payload.write_text(json.dumps(request))
        code = '''import json,os,sys
from optpilot.docker_execution_backend import DockerExecutionBackend
b=DockerExecutionBackend(sys.argv[1],resource_store=sys.argv[2],image_id=sys.argv[3],timeout_seconds=1.2,max_output_bytes=2048)
original=b._command
def command(args,**kwargs):
    result=original(args,**kwargs)
    if args[:2]==['container','start']: os._exit(73)
    return result
b._command=command
b.submit('lost-response',json.load(open(sys.argv[4])))
'''
        process = subprocess.run([sys.executable, "-c", code, str(self.root / "backend"), str(self.store), IMAGE,
                                  str(payload)], capture_output=True, timeout=20)
        self.assertEqual(process.returncode, 73, process.stderr.decode())
        self.backend = self.open()
        before = self.backend.inspect("lost-response")
        self.ids.add(before["backend_execution_id"])
        status, result = self.finish("lost-response", request)
        self.assertEqual(before["backend_execution_id"], status["backend_execution_id"])
        self.assertEqual(result["value"]["stdout"], "effect-once\n")
        for _ in range(2):
            again, value = self.finish("lost-response", request)
            self.assertEqual(again["backend_execution_id"], status["backend_execution_id"])
            self.assertEqual(value, result)
        native_log = self.backend._command(["container", "logs", status["backend_execution_id"]]).stdout
        self.assertEqual(len(native_log.splitlines()), 1)
        self.assertEqual(json.loads(native_log)["value"]["stdout"], "effect-once\n")

    def test_timeout_cancel_invalid_utf8_and_output_limit(self):
        request = self.prepare("import time\ntime.sleep(30)")
        status, result = self.finish("timeout", request)
        self.assertEqual(status["status"], "failed")
        self.assertTrue(result["value"]["timed_out"])
        request = self.prepare("import time\nprint('started',flush=True)\ntime.sleep(30)")
        status = self.backend.submit("cancel", request)
        self.ids.add(status["backend_execution_id"])
        self.assertTrue(self.backend.cancel(status["backend_execution_id"])["accepted"])
        status, result = self.finish("cancel", request)
        self.assertEqual(status["status"], "cancelled", (status, result))
        self.assertTrue(result["value"]["cancelled"])
        request = self.prepare("import os\nos.write(1,b'\\xff')")
        _, result = self.finish("utf8", request)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["value"]["launch_error"], "invalid_utf8")
        request = self.prepare("print('x'*100000)")
        _, result = self.finish("flood", request)
        self.assertTrue(result["value"]["stdout_truncated"])
        self.assertLessEqual(len(result["value"]["stdout"].encode()), 2048)


if __name__ == "__main__":
    unittest.main()
