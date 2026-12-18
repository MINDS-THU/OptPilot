"""Actual isolated Candidate duplex/recovery tests; no Core integration claim."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from optpilot.candidate_runtime import CandidateDockerBackend, candidate_replay_id, freeze_candidate_sdk, freeze_generator_sdk
from optpilot.definition_resources import freeze_directory, freeze_file, read_directory, read_file


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"
PRELUDE = '''import os,sys,json
sys.path.insert(0,os.environ['OPTPILOT_CANDIDATE_SDK'])
from candidate import Channel
channel=Channel('/work/candidate.sqlite3')
start=channel.receive()
assert start['payload']['type']=='program_started'
'''
CONTROLLER = r'''
import json,os,sys,time
from pathlib import Path
from optpilot.candidate_runtime import CandidateDockerBackend
root=Path(sys.argv[1]); saved=json.loads((root/'controller.json').read_text())
backend=CandidateDockerBackend(**saved['config'])
backend.submit('original',saved['request'])
deadline=time.monotonic()+30
while time.monotonic()<deadline:
    state=backend.inspect('original')
    try: outputs=backend.poll_output('original')
    except (OSError,ValueError): outputs=[]
    if outputs:
        with open(root/'controller-exit.json','w') as stream:
            json.dump({'state':state,'outputs':outputs},stream);stream.flush();os.fsync(stream.fileno())
        os._exit(91)
    time.sleep(.05)
raise RuntimeError('Candidate did not emit its actual startup effect receipt.')
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for real Candidate Docker tests")
class CandidateRuntimeDockerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-candidate-real-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.backends = []
        self.native_ids = []
        self.addCleanup(self.cleanup)

    def prepare(self, code, *, options=None, resources=(), role="candidate", **caps):
        index = len(self.backends)
        source = self.root / ("source-" + str(index))
        source.mkdir()
        (source / "main.py").write_text(code)
        backend = CandidateDockerBackend(self.root / ("backend-" + str(index)), resource_store=self.store,
            image_id=os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE), timeout_seconds=caps.pop("timeout_seconds", 30), **caps)
        self.backends.append(backend)
        value = {"program": {"source": freeze_directory(self.store, source), "command": ["python", "main.py"], "options_schema": True},
                 "start": {"message_id": "start", "sequence": 1, "payload": {
                     "type": "program_started", "program_run_id": "actor", "role": role, "options": options}},
                 "sdk": freeze_candidate_sdk(self.store) if role == "candidate" else freeze_generator_sdk(self.store),
                 "resources": list(resources)}
        if role == "generator":
            value["start"]["payload"]["instances"] = []
        prepared = backend.prepare(value, [])
        self.assertTrue(prepared["ready"], prepared)
        return backend, prepared["request"]

    def wait(self, backend, predicate, *, seconds=30):
        deadline = time.monotonic() + seconds
        state = None
        while time.monotonic() < deadline:
            state = backend.inspect("original")
            if state.get("backend_execution_id"):
                self.native_ids.append(state["backend_execution_id"])
            if predicate(state):
                return state
            time.sleep(.05)
        self.fail("Actual Candidate state did not reach expected boundary: " + json.dumps(state))

    def terminal(self, backend):
        return self.wait(backend, lambda state: state["status"] in ("succeeded", "failed", "cancelled", "rejected") and not state["uncertainty"])

    def cleanup(self):
        # Only exact containers whose immutable ownership matches these providers.
        for backend in self.backends:
            with backend.journal.database() as db:
                submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
            for submission in submissions:
                job = backend.journal.read(submission)
                try:
                    native = backend._inspect_container(job)
                except (OSError, ValueError):
                    continue
                result = backend._command(["container", "rm", "--force", native["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_reads_use_same_isolation_and_guardian_output_after_reopen(self):
        code = PRELUDE + '''message=channel.receive()
assert message['payload']['type']=='measurement_started'
channel.send({'type':'service_call','service_id':'seen','service':'save_artifact',
              'arguments':{'id':message['message_id']}},message_id='observed')
'''
        backend, request = self.prepare(code, native_engine_reads=True)
        self.addCleanup(backend._engine_reader.close)
        state = backend.submit("original", request)
        self.assertEqual(state["status"], "running", state)
        container_id = state["backend_execution_id"]
        job = backend.journal.read("original")
        native = backend._inspect_container(job)
        cli = backend._json_command(["container", "inspect", container_id])[0]
        for field in ("Id", "Image", "Config", "HostConfig"):
            self.assertEqual(native[field], cli[field], field)
        self.assertCountEqual(native["Mounts"], cli["Mounts"])
        reopened = CandidateDockerBackend(**backend.config)
        envelope = {"message_id": "measurement", "sequence": 2, "payload": {
            "type": "measurement_started", "measurement_id": "m", "decisions": ["d"], "context": None}}
        first = reopened.deliver_input("original", envelope)
        self.addCleanup(reopened._engine_reader.close)
        self.assertEqual((first["message_id"], first["sequence"]), ("measurement", 2))
        self.assertEqual(self.terminal(reopened)["status"], "succeeded")
        self.assertEqual(reopened.deliver_input("original", envelope)["phase"], "sent")
        output, = reopened.poll_output("original")
        self.assertEqual(output["payload"]["arguments"], {"id": "measurement"})
        self.assertEqual(backend.poll_output("original"), [output])
        self.assertEqual(reopened.journal.read("original")["container_id"], container_id)

    def test_generator_workspace_snapshot_replays_original_bytes_and_preserves_scope(self):
        code = r"""
import json,os,sys
from pathlib import Path
assert json.loads(input())['role'] == 'generator'
root = Path('/work')
asset = root / 'private'
asset.write_bytes(b'original')
asset.chmod(0o600)
folder = root / 'folder'
folder.mkdir()
(folder / 'empty').mkdir()
script = folder / 'run'
script.write_bytes(b'payload')
script.chmod(0o700)
(root / 'link').symlink_to('/optpilot/source/main.py')
os.mkfifo(root / 'pipe')
with (root / 'large').open('wb') as stream:
    stream.truncate(2 * 1024 * 1024 + 1)
for name, path in [('file', '/work/private'), ('tree', 'folder'), ('escape', '/work/../optpilot/source/main.py'),
                   ('link', '/work/link'), ('pipe', '/work/pipe'), ('large', '/work/large')]:
    print(json.dumps({'id': name, 'method': 'save_artifact', 'params': {'path': path}}), flush=True)
assert json.loads(input())['id'] == 'file'
asset.write_bytes(b'replaced')
print(json.dumps({'id': 'after', 'method': 'save_artifact', 'params': {'path': '/work/private'}}), flush=True)
input()
"""
        backend, request = self.prepare(code, role="generator")
        backend.submit("original", request)

        def outputs(expected):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    page = backend.poll_output("original")
                except (OSError, ValueError):
                    page = []
                if len(page) >= expected:
                    return page
                time.sleep(.05)
            self.fail("Actual Generator did not emit its original workspace requests.")

        page = outputs(6)
        self.assertEqual([frame["payload"]["id"] for frame in page], ["file", "tree", "escape", "link", "pipe", "large"])

        def save(name, path, *, sender=backend, journal=None, submission="original"):
            return sender.save_generator_artifact(submission, request_id=name, journal_id=journal or "journal-" + name, path=path)

        with self.assertRaisesRegex(ValueError, "original Generator submission"):
            save("file", "/work/private", submission="other")
        with self.assertRaisesRegex(ValueError, "matching acquired Generator request"):
            save("file", "/work/other")
        self.assertEqual(save("escape", "/work/../optpilot/source/main.py"), {"error": "artifact_unavailable"})
        for name in ("link", "pipe", "large"):
            self.assertEqual(save(name, "/work/" + name), {"error": "artifact_unavailable"})
        folder = save("tree", "folder")["ref"]
        manifest = read_directory(self.store, folder)
        self.assertEqual([(entry["path"], entry.get("executable")) for entry in manifest["entries"]], [("empty", None), ("run", True)])
        self.assertEqual(read_file(self.store, {"class": "File", "ref": manifest["entries"][1]["blob"]}), b"payload")

        original_rpc = backend._rpc

        def lose_capture(job, method, params=None):
            assert method == "save_artifact"
            self.assertIn("snapshot", original_rpc(job, method, params))
            raise OSError("Response lost after guardian commit.")

        with patch.object(backend, "_rpc", side_effect=lose_capture), self.assertRaisesRegex(OSError, "Response lost"):
            save("file", "/work/private")
        backend.deliver_input("original", {"message_id": "reply1", "sequence": 2,
            "payload": {"id": "file", "outcome": "unconfirmed", "error": {"code": "test", "message": "test", "details": None}}})
        outputs(7)
        restarted = CandidateDockerBackend(**backend.config)
        before = save("file", "/work/private", sender=restarted)
        self.assertEqual(read_file(self.store, before["ref"]), b"original")
        after = save("after", "/work/private", sender=restarted)
        self.assertEqual(read_file(self.store, after["ref"]), b"replaced")
        with self.assertRaisesRegex(ValueError, "different original receipt"):
            save("file", "/work/private", sender=restarted, journal="other-journal")
        job = backend.journal.read("original")
        native = backend._inspect_container(job)
        self.assertEqual(backend._command(["container", "rm", "--force", native["Id"]]).returncode, 0)
        self.assertEqual(save("file", "/work/private", sender=restarted), before)

    def test_generator_reads_only_mapped_immutable_artifact_from_original_execution(self):
        original = self.root / "original"
        original.write_bytes(b"frozen file")
        original_ref = freeze_file(self.store, original)
        tree = self.root / "tree"
        tree.mkdir()
        (tree / "empty").mkdir()
        (tree / "leaf").write_bytes(b"frozen tree")
        tree_ref = freeze_directory(self.store, tree)
        code = r"""
import json,os
from pathlib import Path
start = json.loads(input())
for identity, ref in start['options'].items():
    print(json.dumps({'id': identity, 'method': 'read_artifact', 'params': {'ref': ref}}), flush=True)
for value in (b'frozen file', b'frozen tree'):
    reply = json.loads(input())
    path = Path(reply['value']['path'])
    assert path.parent == Path('/artifacts')
    if path.is_dir():
        assert (path / 'empty').is_dir()
        path = path / 'leaf'
    assert path.read_bytes() == value
    for action in (lambda: path.write_bytes(b'changed'), lambda: path.rename('/artifacts/changed'),
                   lambda: os.chmod(path, 0o666), lambda: os.listdir('/artifacts')):
        try:
            action()
        except PermissionError:
            pass
        else:
            raise AssertionError('artifact grant could be mutated or enumerated')
"""
        backend, request = self.prepare(code, role="generator", options={"file": original_ref, "tree": tree_ref})
        backend.submit("original", request)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if len(backend.poll_output("original")) == 2:
                    break
            except (OSError, ValueError):
                pass
            time.sleep(.05)
        else:
            self.fail("Actual Generator did not emit its original read requests.")

        def read(identity, ref, *, sender=backend, journal_id=None):
            return sender.read_generator_artifact("original", request_id=identity, ref=ref,
                                                  journal_id=journal_id or "journal-" + identity)

        with self.assertRaisesRegex(ValueError, "matching acquired Generator request"):
            read("file", tree_ref)
        original_rpc = backend._rpc

        def lose_mapping(job, method, params=None):
            assert method == "read_artifact"
            self.assertIn("path", original_rpc(job, method, params))
            raise OSError("Response lost after artifact mapping.")

        with patch.object(backend, "_rpc", side_effect=lose_mapping), self.assertRaisesRegex(OSError, "Response lost"):
            read("file", original_ref)
        restarted = CandidateDockerBackend(**backend.config)
        for sequence, identity, ref in ((2, "file", original_ref), (3, "tree", tree_ref)):
            receipt = read(identity, ref, sender=restarted)
            self.assertTrue(receipt["path"].startswith("/artifacts/"))
            self.assertEqual(receipt, read(identity, ref, sender=restarted))
            if identity == "file":
                with self.assertRaisesRegex(ValueError, "could not confirm"):
                    read(identity, ref, sender=restarted, journal_id="incorrect-journal")
            restarted.deliver_input("original", {"message_id": "reply-" + identity, "sequence": sequence,
                "payload": {"id": identity, "outcome": "ok", "value": receipt}})
        self.assertEqual(self.terminal(restarted)["status"], "succeeded", restarted.submission_result("original"))

    def test_actual_controller_exit_and_lost_delivery_recover_same_process_and_effect(self):
        code = PRELUDE + '''from pathlib import Path
counter=Path('/work/effect-count')
counter.write_text(str(int(counter.read_text())+1 if counter.exists() else 1))
channel.send({'type':'service_call','service_id':'startup','service':'save_artifact',
              'arguments':{'count':int(counter.read_text()),'pid':os.getpid()}},message_id='startup-effect')
assert channel.receive()['payload']['type']=='measurement_started'
channel.send({'type':'service_call','service_id':'done','service':'save_artifact',
              'arguments':{'count':int(counter.read_text()),'pid':os.getpid()}},message_id='finished')
'''
        backend, request = self.prepare(code)
        (self.root / "controller.json").write_text(json.dumps({"config": backend.config, "request": request}))
        child = subprocess.Popen([sys.executable, "-c", CONTROLLER, str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, errors = child.communicate(timeout=40)
        except BaseException:
            child.kill()
            child.wait(timeout=5)
            raise
        self.assertEqual(child.returncode, 91, (output, errors))
        original = json.loads((self.root / "controller-exit.json").read_text())
        recovered = CandidateDockerBackend(**backend.config)
        state = recovered.submit("original", request)
        self.assertEqual(state["backend_execution_id"], original["state"]["backend_execution_id"])
        self.assertEqual(recovered.poll_output("original"), original["outputs"])
        envelope = {"message_id": "measurement", "sequence": 2, "payload": {
            "type": "measurement_started", "measurement_id": "m", "decisions": ["d"], "context": None}}
        rpc = recovered._rpc
        dropped = False

        def lose_once(job, method, params=None):
            nonlocal dropped
            result = rpc(job, method, params)
            if method == "deliver" and not dropped:
                dropped = True
                raise OSError("actual delivery response deliberately lost")
            return result

        recovered._rpc = lose_once
        with self.assertRaises(OSError):
            recovered.deliver_input("original", envelope)
        recovered.deliver_input("original", envelope)
        finished = self.terminal(recovered)
        self.assertEqual(finished["status"], "succeeded")
        messages = recovered.poll_output("original")
        self.assertEqual([item["message_id"] for item in messages], ["startup-effect", "finished"])
        self.assertEqual(messages[0]["payload"]["arguments"], messages[1]["payload"]["arguments"])
        count = recovered._command(["container", "exec", "--user", "65532:65532", finished["backend_execution_id"],
                                    "/usr/local/bin/python3", "-I", "-c", "print(open('/work/effect-count').read())"])
        self.assertEqual(count.returncode, 0)
        self.assertEqual(count.stdout.strip(), b"1")
        result = recovered.results(finished["backend_execution_id"])
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["value"]["exit_code"], 0)
        self.assertEqual(result, recovered.results(finished["backend_execution_id"]))

    def test_actual_resume_attempt_writes_original_bytes_once_after_lost_receipt(self):
        # Read raw lines deliberately: the mini SDK normally deduplicates them.
        code = '''import json,os,sys
for count,line in enumerate(sys.stdin,1):
    value=json.loads(line)
    print(json.dumps({'message_id':'read-'+str(count),'sequence':count,'payload':{
      'type':'service_call','service_id':'read-'+str(count),'service':'save_artifact',
      'arguments':{'count':count,'pid':os.getpid(),'envelope':value}}}),flush=True)
    if value['message_id']=='finish':break
'''
        backend, request = self.prepare(code)
        backend.submit("original", request)
        state = self.wait(backend, lambda state: state["status"] == "running" and not state["uncertainty"])

        def output_count(provider, count):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                values = provider.poll_output("original")
                if len(values) >= count:
                    self.assertEqual(len(values), count)
                    return values
                time.sleep(.02)
            self.fail("Original Candidate did not consume the expected pipe writes.")

        output_count(backend, 1)
        envelope = {"message_id": "error", "sequence": 2, "payload": {
            "type": "interface_error", "related_message_id": "unknown", "code": "unsupported"}}
        backend.deliver_input("original", envelope)
        output_count(backend, 2)
        backend.deliver_input("original", envelope)
        attempt = candidate_replay_id("resume-one", "error")
        rpc = backend._rpc
        dropped = False

        def lose_once(job, method, params=None):
            nonlocal dropped
            result = rpc(job, method, params)
            if method == "replay" and not dropped:
                dropped = True
                raise OSError("Actual replay receipt lost after guardian journal admission.")
            return result

        backend._rpc = lose_once
        with self.assertRaises(OSError):
            backend.replay_input("original", envelope, replay_id=attempt)
        recovered = CandidateDockerBackend(**backend.config)
        recovered.replay_input("original", envelope, replay_id=attempt)
        output_count(recovered, 3)
        self.assertEqual(recovered.replay_input("original", envelope, replay_id=attempt)["phase"], "sent")
        next_attempt = candidate_replay_id("resume-two", "error")
        recovered.replay_input("original", envelope, replay_id=next_attempt)
        output_count(recovered, 4)
        self.assertEqual(recovered.replay_input("original", envelope, replay_id=next_attempt)["phase"], "sent")
        finish = {**envelope, "message_id": "finish", "sequence": 3}
        recovered.deliver_input("original", finish)
        terminal = self.terminal(recovered)
        self.assertEqual(terminal["backend_execution_id"], state["backend_execution_id"])
        self.assertEqual(terminal["status"], "succeeded")
        values = output_count(recovered, 5)
        arguments = [value["payload"]["arguments"] for value in values]
        self.assertEqual(len({value["pid"] for value in arguments}), 1)
        self.assertEqual([value["envelope"] for value in arguments], [request["input"]["start"], envelope, envelope, envelope, finish])
        with recovered.channel.database() as db:
            rows = db.execute("SELECT replay_id,receipt FROM replays ORDER BY rowid").fetchall()
        self.assertEqual([row[0] for row in rows], [attempt, next_attempt])
        self.assertTrue(all(json.loads(row[1])["phase"] == "sent" for row in rows))

    def test_actual_candidate_cannot_access_guardian_host_network_or_ungranted_files(self):
        secret = self.root / "host-secret"
        secret.write_text("not-granted")
        granted = self.root / "granted.txt"
        granted.write_text("allowed")
        resource = freeze_file(self.store, granted)
        code = PRELUDE + '''import socket,signal
options=start['payload']['options'];probes={}
probes['extra_fds']=all(not os.path.exists('/proc/self/fd/'+str(i)) for i in range(3,16))
def denied(name,action):
 try: action();probes[name]=False
 except OSError: probes[name]=True
resource=next(iter(json.loads(os.environ['OPTPILOT_RESOURCES']).values()))
assert open(resource).read()=='allowed'
denied('source_write',lambda:open('main.py','w'))
denied('source_chmod',lambda:os.chmod('main.py',0o777))
denied('grant_write',lambda:open(resource,'w'))
denied('grant_chmod',lambda:os.chmod(resource,0o777))
denied('host_file',lambda:open(options['host_path']))
denied('extra_grant',lambda:open('/optpilot/resources/1'))
denied('guardian_database',lambda:open('/control/messages.sqlite3'))
denied('guardian_fd',lambda:open('/proc/1/fd/1','w'))
denied('guardian_signal',lambda:os.kill(1,signal.SIGTERM))
denied('guardian_runtime_write',lambda:open('/optpilot/runtime/guardian.py','w'))
denied('docker_socket',lambda:socket.socket(socket.AF_UNIX).connect('/var/run/docker.sock'))
denied('guardian_socket',lambda:socket.socket(socket.AF_UNIX).connect('/control/channel.sock'))
connection=socket.socket();connection.settimeout(.3)
denied('external_network',lambda:connection.connect(('1.1.1.1',80)))
probes['host_environment']='OPTPILOT_HOST_SECRET_CANARY' not in os.environ
status=dict(line.split(':',1) for line in open('/proc/self/status') if ':' in line)
probes['identity']=os.getuid()==65532 and os.getgid()==65532 and os.getgroups()==[]
probes['caps']=all(int(status[name].strip(),16)==0 for name in ('CapInh','CapPrm','CapEff','CapAmb'))
probes['nnp']=status['NoNewPrivs'].strip()=='1'
# Private namespace loopback is allowed; do not describe network=none as absent sockets.
loopback=socket.socket();loopback.bind(('127.0.0.1',0));probes['private_loopback']=True
channel.send({'type':'service_call','service_id':'probes','service':'save_artifact','arguments':probes},message_id='probes')
'''
        old = os.environ.get("OPTPILOT_HOST_SECRET_CANARY")
        os.environ["OPTPILOT_HOST_SECRET_CANARY"] = "must-not-enter-candidate"
        try:
            backend, request = self.prepare(code, options={"host_path": str(secret)}, resources=[resource])
            backend.submit("original", request)
            state = self.terminal(backend)
        finally:
            if old is None:
                os.environ.pop("OPTPILOT_HOST_SECRET_CANARY", None)
            else:
                os.environ["OPTPILOT_HOST_SECRET_CANARY"] = old
        self.assertEqual(state["status"], "succeeded", backend.results(state["backend_execution_id"]))
        probes = backend.poll_output("original")[0]["payload"]["arguments"]
        self.assertTrue(probes)
        self.assertTrue(all(probes.values()), probes)

    def test_terminal_wait_also_kills_and_reaps_escaped_descendants(self):
        code = PRELUDE + '''import time
pid=os.fork()
if pid==0:
 os.setsid()
 for fd in (0,1,2):
  os.close(fd)
 while True:time.sleep(1)
channel.send({'type':'service_call','service_id':'fork','service':'save_artifact','arguments':{'descendant':pid}},message_id='fork')
'''
        backend, request = self.prepare(code)
        backend.submit("original", request)
        state = self.terminal(backend)
        self.assertEqual(state["status"], "succeeded", backend.results(state["backend_execution_id"]))
        self.assertTrue(state["native"]["guardian"]["sandbox_empty"])
        pid = backend.poll_output("original")[0]["payload"]["arguments"]["descendant"]
        check = backend._command(["container", "exec", "--user", "0:0", state["backend_execution_id"],
            "/usr/local/bin/python3", "-I", "-c", "import os;print(os.path.exists('/proc/" + str(pid) + "'))"])
        self.assertEqual(check.stdout.strip(), b"False")

    def test_cancellation_and_runtime_timeout_keep_actual_wait_diagnostics(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                backend, request = self.prepare(PRELUDE + "import time\ntime.sleep(60)\n", timeout_seconds=30 if cancelled else 1)
                backend.submit("original", request)
                if cancelled:
                    state = self.wait(backend, lambda value: value["status"] == "running" and not value["uncertainty"])
                    self.assertTrue(backend.cancel(state["backend_execution_id"])["accepted"])
                state = self.terminal(backend)
                result = backend.results(state["backend_execution_id"])
                self.assertEqual(state["status"], "cancelled" if cancelled else "failed")
                self.assertIsNotNone(result["value"]["exit_code"])
                self.assertEqual(result["value"]["cancelled"], cancelled)
                if not cancelled:
                    self.assertEqual(result["value"]["protocol_error"], "runtime_timeout")
                self.assertTrue(state["native"]["guardian"]["sandbox_empty"])


if __name__ == "__main__":
    unittest.main()
